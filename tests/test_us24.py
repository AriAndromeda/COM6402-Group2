import pytest
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse


pytestmark = pytest.mark.django_db

USERNAME = "public_resident"
PASSWORD = "Meadow!River-7249"


@pytest.fixture
def client():
    return Client()


def register(client, **overrides):
    data = {"username": USERNAME, "password1": PASSWORD, "password2": PASSWORD}
    return client.post(reverse("dashboard:register"), data | overrides)


def test_public_account_lifecycle(client, django_user_model, monkeypatch):
    staff_group = Group.objects.create(name="Heat Shield Staff")
    monkeypatch.setenv("HEATSHIELD_API_TOKEN_PUBLIC_RESIDENT", "test-token")
    assert register(client, is_staff="1", is_superuser="1", groups=staff_group.pk).url == reverse(
        "dashboard:public_login"
    )
    user = django_user_model.objects.get(username=USERNAME)
    assert user.password != PASSWORD
    assert user.check_password(PASSWORD)
    assert not user.is_staff and not user.is_superuser and not user.groups.exists()

    login = reverse("dashboard:public_login")
    home = reverse("dashboard:public_home")
    logout = reverse("dashboard:public_logout")
    assert client.get(home).url == f"{login}?next={home}"
    assert client.post(login, {"username": USERNAME, "password": "wrong"}).context["form"].errors
    response = client.post(login, {"username": USERNAME, "password": PASSWORD, "next": "https://example.com/"})
    assert response.url == home
    assert USERNAME in client.get(home).content.decode()

    assert client.get(reverse("dashboard:index")).status_code == 403
    detail = reverse("dashboard:request_detail", args=[1])
    assert client.get(detail).status_code == 403
    assert client.post(detail, {"status": "completed"}).status_code == 403
    assert client.get(reverse("admin:index")).url.startswith(reverse("admin:login"))

    assert client.get(logout).status_code == 405
    assert client.post(logout).url == login
    assert client.get(home).url == f"{login}?next={home}"


@pytest.mark.parametrize(("overrides", "field"), [
    ({"username": ""}, "username"),
    ({"username": "invalid username"}, "username"),
    ({"password1": "123", "password2": "123"}, "password2"),
    ({"password2": "does not match"}, "password2"),
])
def test_invalid_registration_is_rejected(client, django_user_model, overrides, field):
    response = register(client, **overrides)
    assert field in response.context["form"].errors
    assert not django_user_model.objects.exists()


def test_duplicate_username_is_rejected(client, django_user_model):
    django_user_model.objects.create_user(USERNAME, password=PASSWORD)
    for username in (USERNAME, USERNAME.upper()):
        assert "username" in register(client, username=username).context["form"].errors
    assert django_user_model.objects.count() == 1


def test_account_forms_require_csrf(django_user_model):
    client = Client(enforce_csrf_checks=True)
    assert register(client).status_code == 403
    login = reverse("dashboard:public_login")
    assert client.post(login, {"username": USERNAME, "password": PASSWORD}).status_code == 403
    client.force_login(django_user_model.objects.create_user(USERNAME, password=PASSWORD))
    assert client.post(reverse("dashboard:public_logout")).status_code == 403
    assert client.get(reverse("dashboard:public_home")).status_code == 200
