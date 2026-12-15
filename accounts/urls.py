from django.urls import path
from .views import (
    signup_view,
    login_view,
    otp_view,
    resend_otp_view,
    logout_view,
    forgot_password_view,
    password_reset_view,
    encryption_key_view,
)

urlpatterns = [
    path("signup/", signup_view, name="signup"),
    path("login/", login_view, name="login"),
    path("otp/", otp_view, name="otp"),
    path("resend_otp/", resend_otp_view, name="resend_otp"),
    path("logout/", logout_view, name="logout"),
    path("password/forgot/", forgot_password_view, name="forgot_password"),
    path("password/reset/", password_reset_view, name="password_reset"),
    path("encryption-key/", encryption_key_view, name="encryption_key"),
]
