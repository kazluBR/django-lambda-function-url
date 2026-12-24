import logging

from django.shortcuts import render

from .models import Category

logger = logging.getLogger()


def hello(request):
    """Home page: greeting plus the category showcase.

    Categories are managed in the Admin; the home page lists them
    with image, name and description, and shows a friendly empty
    state until the first one is created. This is the sample app
    that proves the whole path works after a deploy: database
    reads, media storage and static files.
    """
    resource = request.GET.get("r", "World")
    logger.debug(request.headers.get("User-Agent", None))
    logger.info("Send hello to %s", resource)
    categories = Category.objects.all()
    return render(
        request, "index.html", {"name": resource, "categories": categories}
    )
