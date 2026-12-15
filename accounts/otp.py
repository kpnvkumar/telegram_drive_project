import secrets

from django.contrib.auth.hashers import check_password, make_password


def generate_otp():
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(otp):
    return make_password(otp)


def verify_otp(otp_hash, user_input):
    return check_password(user_input, otp_hash)
