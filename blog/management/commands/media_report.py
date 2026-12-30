"""Uploaded files, by who can see them (blog/views/media.py). Read-only.

    manage.py media_report           counts
    manage.py media_report --list    and the names of files not everyone sees

A file nothing refers to - the picture of a deleted post, one that was
replaced, an old avatar - is served to nobody, but stays on disk. Removing it
is left to a person, after a backup: this command never deletes.
"""
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand

from blog.views import media


def _files(folder=""):
    folders, files = default_storage.listdir(folder)
    prefix = f"{folder}/" if folder else ""
    for name in sorted(files):
        yield prefix + name
    for name in sorted(folders):
        yield from _files(prefix + name)


def classify(name):
    if not media.is_servable(name):
        return "not an image"
    if media.is_public(name):
        return "public"
    return "limited" if any(posts.exists() for posts in media.posts_showing(name)) else "unused"


class Command(BaseCommand):
    help = "Report which uploaded files are public, limited to some people, or unused. Changes nothing."

    def add_arguments(self, parser):
        parser.add_argument("--list", action="store_true", help="also name the files that are not public")

    def handle(self, *args, **options):
        groups = {"public": [], "limited": [], "unused": [], "not an image": []}
        if default_storage.exists(""):
            for name in _files():
                groups[classify(name)].append(name)
        for kind, names in groups.items():
            self.stdout.write(f"{kind}: {len(names)}")
            if options["list"] and kind != "public":
                for name in names:
                    self.stdout.write(f"  {name}")
