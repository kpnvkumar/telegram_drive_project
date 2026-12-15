from functools import wraps

from django.shortcuts import redirect

from .db import users_collection


def login_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        email = request.session.get("user_email")
        if not email:
            return redirect("accounts:login")

        user = users_collection.find_one({"email": email})
        if not user or user.get("disabled") or request.session.get("auth_version", 0) != user.get(
            "auth_version", 0
        ):
            request.session.flush()
            return redirect("accounts:login")

        return view_func(request, *args, **kwargs)

    return wrapper


