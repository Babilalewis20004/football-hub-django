from django.db import models
from django.utils.text import slugify


class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(unique=True, blank=True, db_index=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Category"
        verbose_name_plural = "Categories"

    def save(self, *args, **kwargs):
        if not self.slug:
            # Empty for names with no ASCII letters or digits; see Post.save.
            max_length = self._meta.get_field("slug").max_length
            base_slug = (slugify(self.name) or "category")[:max_length].strip("-") or "category"
            slug = base_slug
            counter = 1

            while Category.objects.filter(slug=slug).exists():
                suffix = f"-{counter}"
                # Names are up to 100 characters, the slug column 50 (OI-5).
                slug = f"{base_slug[:max_length - len(suffix)].rstrip('-')}{suffix}"
                counter += 1

            self.slug = slug

        super().save(*args, **kwargs)

    def __str__(self):
        return self.name
