from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

app_name = "dashboard"

urlpatterns = [
    path("", views.index, name="index"),
    path("duplicates/", views.duplicates, name="duplicates"),
    path("requests/<int:request_id>/duplicate-history/", views.duplicate_history, name="duplicate_history"),
    path(
        "requests/<int:request_id>/duplicate-history/bookings/<int:booking_id>/cancel/",
        views.cancel_duplicate_booking,
        name="cancel_duplicate_booking",
    ),

    path("accounts/", views.public_home, name="public_home"),
    path("accounts/register/", views.register, name="register"),
    path(
        "accounts/login/",
        auth_views.LoginView.as_view(
            template_name="dashboard/public_account.html",
            next_page="dashboard:public_home",
            redirect_authenticated_user=True,
        ),
        name="public_login",
    ),
    path(
        "accounts/logout/",
        auth_views.LogoutView.as_view(next_page="dashboard:public_login"),
        name="public_logout",
    ),

    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="dashboard/login.html",
            redirect_authenticated_user=True,
        ),
        name="login",
    ),
    path(
        "logout/",
        auth_views.LogoutView.as_view(next_page="dashboard:login"),
        name="logout",
    ),

    path(
        "requests/<int:request_id>/",
        views.request_detail,
        name="request_detail",
    ),
    path("requests/<int:request_id>/triage/", views.triage_review, name="triage_review"),
]
