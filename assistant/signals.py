from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from blog.models import Post

from .embeddings import embeddings_configured
from .models import PostChunk
from .tasks import enqueue_post_index


@receiver(post_save, sender=Post, dispatch_uid='assistant_queue_post_reindex')
def queue_post_reindex(sender, instance, raw=False, **kwargs):
    """Keep the assistant's index in step with posts.

    Published posts are (re)indexed; a post that is no longer published has
    its chunks removed. Deleted posts need nothing: PostChunk cascades.
    Without an embedding model configured this does nothing at all (no
    queries), so the site behaves exactly as before.
    """
    if raw or not embeddings_configured():
        return
    if not instance.is_published and not PostChunk.objects.filter(post_id=instance.pk).exists():
        # A draft with nothing indexed: nothing to add or remove.
        return

    post_id = instance.pk
    # After commit, so the worker never reads a half-saved post.
    transaction.on_commit(lambda: enqueue_post_index(post_id))
