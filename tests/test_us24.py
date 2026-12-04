import pytest
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import Group
from django.db import IntegrityError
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


def test_signed_in_user_cannot_register_another_account(client, django_user_model):
    user = django_user_model.objects.create_user("existing_resident", password=PASSWORD)
    client.force_login(user)

    assert register(client).url == reverse("dashboard:public_home")
    assert not django_user_model.objects.filter(username=USERNAME).exists()
    assert client.session["_auth_user_id"] == str(user.pk)


def test_staff_public_home_redirects_to_dashboard(client, django_user_model):
    staff = django_user_model.objects.create_user("staff_resident", password=PASSWORD)
    staff.groups.add(Group.objects.create(name="Heat Shield Staff"))
    client.force_login(staff)

    response = client.get(reverse("dashboard:public_home"))
    assert response.status_code == 302
    assert response.url == reverse("dashboard:index")


def test_signed_in_users_are_redirected_away_from_login_pages(client, django_user_model):
    """Already-authenticated visitors should not hit login dead-ends again."""
    public_user = django_user_model.objects.create_user("signed_in_resident", password=PASSWORD)
    client.force_login(public_user)

    public_login = client.get(reverse("dashboard:public_login"))
    assert public_login.status_code == 302
    assert public_login.url == reverse("dashboard:public_home")

    staff = django_user_model.objects.create_user("signed_in_staff", password=PASSWORD)
    staff.groups.add(Group.objects.create(name="Heat Shield Staff"))
    client.force_login(staff)

    staff_login = client.get(reverse("dashboard:login"))
    assert staff_login.status_code == 302
    assert staff_login.url == "/"


def test_username_taken_after_validation_is_rejected(client, django_user_model, monkeypatch):
    validate = UserCreationForm.is_valid

    def validate_then_claim_username(form):
        valid = validate(form)
        if valid:
            # Simulate another signup committing after validation but before the insert.
            django_user_model.objects.create_user(USERNAME, password="Existing-Account!6245")
        return valid

    monkeypatch.setattr(UserCreationForm, "is_valid", validate_then_claim_username)

    response = register(client)

    assert response.status_code == 200
    assert "already exists" in response.context["form"].errors["username"][0]
    existing = django_user_model.objects.get(username=USERNAME)
    assert existing.check_password("Existing-Account!6245")
    assert "_auth_user_id" not in client.session


def test_unrelated_integrity_error_is_not_reported_as_duplicate(client, django_user_model, monkeypatch):
    def fail_save(form):
        django_user_model.objects.create_user(form.cleaned_data["username"], password=PASSWORD)
        raise IntegrityError("Unexpected write constraint")

    monkeypatch.setattr(UserCreationForm, "save", fail_save)

    with pytest.raises(IntegrityError, match="Unexpected write constraint"):
        register(client)

    assert not django_user_model.objects.filter(username=USERNAME).exists()
    assert "_auth_user_id" not in client.session


def test_account_forms_require_csrf(django_user_model):
    client = Client(enforce_csrf_checks=True)
    assert register(client).status_code == 403
    login = reverse("dashboard:public_login")
    assert client.post(login, {"username": USERNAME, "password": PASSWORD}).status_code == 403
    client.force_login(django_user_model.objects.create_user(USERNAME, password=PASSWORD))
    assert client.post(reverse("dashboard:public_logout")).status_code == 403
    assert client.get(reverse("dashboard:public_home")).status_code == 200
