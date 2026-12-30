from django.shortcuts import render

from blog.services.homepage import get_homepage_context


def home(request):
    return render(request, "blog/home.html", get_homepage_context())
