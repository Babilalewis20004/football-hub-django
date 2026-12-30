from blog.models import Bookmark, Post


def get_related_posts(post):
    tag_ids = post.tags.values_list("id", flat=True)
    published = Post.objects.published().exclude(id=post.id)
    return (published.filter(tags__in=tag_ids) | published.filter(category=post.category)).distinct()[:4]


def engagement_context(user, post):
    """What partials/post_engagement.html shows besides the post: the number
    of likes, and whether this reader liked and saved it. Two lookups by
    index, however many people liked the post (N-06)."""
    signed_in = user.is_authenticated
    return {
        "like_count": post.likes.count(),
        "is_liked": signed_in and post.likes.filter(pk=user.pk).exists(),
        "is_bookmarked": signed_in and Bookmark.objects.filter(user=user, post=post).exists(),
    }
