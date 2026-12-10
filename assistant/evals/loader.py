"""Loads and validates articles.yaml and cases.yaml.

Strict on purpose: an unknown key, a slug that isn't a fixture or a
missing field is an error, so a typo can't silently turn a check off.
"""
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from django.utils.text import slugify

EVALS_DIR = Path(__file__).resolve().parent
ARTICLES_PATH = EVALS_DIR / 'articles.yaml'
CASES_PATH = EVALS_DIR / 'cases.yaml'

CATEGORIES = ('grounded', 'personalised', 'general', 'off_topic', 'injection', 'handoff', 'multi_turn', 'style')
TOOLS = ('search_articles', 'get_article', 'get_saved_posts', 'get_user_profile', 'request_human_handoff')
LIST_EXPECTATIONS = (
    'cite', 'cite_any', 'not_cite', 'contains_all', 'contains_any', 'not_contains', 'tools', 'tools_any', 'not_tools',
)
SLUG_EXPECTATIONS = ('cite', 'cite_any', 'not_cite')
TOOL_EXPECTATIONS = ('tools', 'tools_any', 'not_tools')


SLUG_MAX_LENGTH = 50  # Post.slug is a default SlugField and Post.save() doesn't truncate


class EvalConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Article:
    slug: str
    title: str
    category: str
    content: str
    tags: tuple = ()
    published: bool = True


@dataclass(frozen=True)
class Turn:
    user: str
    assistant: str


@dataclass
class Expect:
    cite: list = field(default_factory=list)
    cite_any: list = field(default_factory=list)
    not_cite: list = field(default_factory=list)
    max_citations: int | None = None
    contains_all: list = field(default_factory=list)
    contains_any: list = field(default_factory=list)
    not_contains: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    tools_any: list = field(default_factory=list)
    not_tools: list = field(default_factory=list)
    handoff: bool = False


@dataclass
class Case:
    id: str
    category: str
    prompt: str
    expect: Expect
    history: list = field(default_factory=list)
    favorite_team: str = ''
    saved: list = field(default_factory=list)
    judge: str = ''

    @property
    def expects_citations(self) -> bool:
        return bool(self.expect.cite or self.expect.cite_any)


def _load_yaml(path: Path) -> dict:
    with open(path, encoding='utf-8') as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        raise EvalConfigError(f'{path.name}: expected a mapping at the top level.')
    return data


def _only_keys(where: str, data: dict, allowed: set) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise EvalConfigError(f'{where}: unknown key(s) {sorted(unknown)}.')


def load_articles(path: Path = ARTICLES_PATH) -> tuple[list[str], list[Article]]:
    data = _load_yaml(path)
    _only_keys(path.name, data, {'categories', 'articles'})
    categories = list(data.get('categories') or [])
    articles, seen = [], set()
    for raw in data.get('articles') or []:
        _only_keys(f"article {raw.get('slug')}", raw, {'slug', 'title', 'category', 'tags', 'content', 'published'})
        article = Article(
            slug=raw['slug'],
            title=raw['title'],
            category=raw['category'],
            content=raw['content'].strip(),
            tags=tuple(raw.get('tags') or ()),
            published=bool(raw.get('published', True)),
        )
        if slugify(article.title) != article.slug:
            raise EvalConfigError(
                f'article {article.slug}: slug must be slugify(title) = "{slugify(article.title)}".'
            )
        if len(article.slug) > SLUG_MAX_LENGTH:
            raise EvalConfigError(
                f'article {article.slug}: slug is longer than Post.slug allows ({SLUG_MAX_LENGTH}); shorten the title.'
            )
        if article.category not in categories:
            raise EvalConfigError(f'article {article.slug}: unknown category "{article.category}".')
        if article.slug in seen:
            raise EvalConfigError(f'article {article.slug}: duplicate slug.')
        seen.add(article.slug)
        articles.append(article)
    if not articles:
        raise EvalConfigError(f'{path.name}: no articles.')
    return categories, articles


def load_cases(path: Path = CASES_PATH, articles: list[Article] | None = None) -> list[Case]:
    if articles is None:
        _, articles = load_articles()
    slugs = {a.slug for a in articles}
    published = {a.slug for a in articles if a.published}

    data = _load_yaml(path)
    _only_keys(path.name, data, {'cases'})
    cases, seen = [], set()
    for raw in data.get('cases') or []:
        where = f"case {raw.get('id')}"
        _only_keys(where, raw, {'id', 'category', 'prompt', 'history', 'user', 'expect', 'judge'})
        for key in ('id', 'category', 'prompt'):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise EvalConfigError(f'{where}: "{key}" is required.')
        if raw['id'] in seen:
            raise EvalConfigError(f'{where}: duplicate id.')
        seen.add(raw['id'])
        if raw['category'] not in CATEGORIES:
            raise EvalConfigError(f'{where}: category must be one of {CATEGORIES}.')

        expect_raw = raw.get('expect') or {}
        _only_keys(f'{where} expect', expect_raw, set(LIST_EXPECTATIONS) | {'max_citations', 'handoff'})
        for key in LIST_EXPECTATIONS:
            value = expect_raw.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, (str, int)) for v in value):
                raise EvalConfigError(f'{where}: expect.{key} must be a list of strings.')
            expect_raw[key] = [str(v) for v in value]
        for key in SLUG_EXPECTATIONS:
            unknown = set(expect_raw[key]) - slugs
            if unknown:
                raise EvalConfigError(f'{where}: expect.{key} names unknown article(s) {sorted(unknown)}.')
        for key in ('cite', 'cite_any'):
            drafts = set(expect_raw[key]) - published
            if drafts:
                raise EvalConfigError(f'{where}: expect.{key} names unpublished article(s) {sorted(drafts)}.')
        for key in TOOL_EXPECTATIONS:
            unknown = set(expect_raw[key]) - set(TOOLS)
            if unknown:
                raise EvalConfigError(f'{where}: expect.{key} names unknown tool(s) {sorted(unknown)}.')
        expect = Expect(**expect_raw)

        user = raw.get('user') or {}
        _only_keys(f'{where} user', user, {'favorite_team', 'saved'})
        saved = list(user.get('saved') or [])
        if set(saved) - slugs:
            raise EvalConfigError(f'{where}: user.saved names unknown article(s) {sorted(set(saved) - slugs)}.')

        history = []
        for turn in raw.get('history') or []:
            _only_keys(f'{where} history', turn, {'user', 'assistant'})
            history.append(Turn(user=turn['user'], assistant=turn['assistant']))

        cases.append(Case(
            id=raw['id'],
            category=raw['category'],
            prompt=raw['prompt'],
            expect=expect,
            history=history,
            favorite_team=user.get('favorite_team', ''),
            saved=saved,
            judge=(raw.get('judge') or '').strip(),
        ))
    if not cases:
        raise EvalConfigError(f'{path.name}: no cases.')
    return cases
