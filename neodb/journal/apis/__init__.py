from .article import *  # noqa
from .attachment import *  # noqa
from .collection import *  # noqa
from .comment import *  # noqa
from .note import *  # noqa
from .review import *  # noqa
from .shelf import *  # noqa
from .tag import *  # noqa
from .post import *  # noqa
from .search import *  # noqa

from journal.models import (
    Article,
    Collection,
    Comment,
    Note,
    Piece,
    Review,
    ShelfMember,
)

from .article import ArticleSchema
from .collection import CollectionSchema
from .comment import CommentSchema
from .note import NoteSchema
from .review import ReviewSchema
from .shelf import MarkSchema

Piece.webhook_schemas.update(
    {
        ShelfMember: MarkSchema,
        Note: NoteSchema,
        Comment: CommentSchema,
        Review: ReviewSchema,
        Collection: CollectionSchema,
        Article: ArticleSchema,
    }
)
