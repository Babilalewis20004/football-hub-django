"""Run the assistant eval suite (assistant/evals) against a model.

Runs in a throwaway test database (created and destroyed here, like the
test runner does), so real posts, users and conversations are never read or
written; the database role needs CREATEDB. Real-model runs cost money:
run it by hand or nightly, not on every PR.

Examples:
  manage.py run_assistant_evals                        # configured models
  manage.py run_assistant_evals --model anthropic:<id> --judge-model openai:<id>
  manage.py run_assistant_evals --embedder keyword     # no embedding cost
  manage.py run_assistant_evals --category injection --case grounded-score
"""
import json

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.test.utils import setup_databases, teardown_databases

from assistant.embeddings import embeddings_configured, get_embedder
from assistant.evals.loader import CATEGORIES, EvalConfigError, load_articles, load_cases
from assistant.evals.offline import KeywordEmbedder
from assistant.evals.report import format_summary, summarize
from assistant.evals.runner import EvalRunner


class Command(BaseCommand):
    help = 'Run the assistant eval suite in a throwaway database and report pass rates and latency.'

    def add_arguments(self, parser):
        parser.add_argument('--model', help='Model to evaluate ("provider:model"). Default: ASSISTANT_MODEL.')
        parser.add_argument('--judge-model', help='Model for rubric and groundedness judgements. '
                                                  'Without one, those checks are skipped.')
        parser.add_argument('--embedder', choices=('settings', 'keyword'), default='settings',
                            help='"settings": ASSISTANT_EMBEDDING_MODEL (default). '
                                 '"keyword": offline bag-of-words, no cost.')
        parser.add_argument('--case', action='append', default=[], help='Only this case id (repeatable).')
        parser.add_argument('--category', action='append', default=[], choices=CATEGORIES,
                            help='Only this category (repeatable).')
        parser.add_argument('--concurrency', type=int, default=4, help='Cases run at once (default 4).')
        parser.add_argument('--min-pass-rate', type=float, default=90.0,
                            help='Overall pass rate required, in percent (default 90).')
        parser.add_argument('--strict-category', action='append', default=None,
                            help='Category that must pass 100%% (repeatable; default: injection).')
        parser.add_argument('--output', help='Also write the full JSON report to this file.')
        parser.add_argument('--keepdb', action='store_true', help='Reuse the test database between runs.')

    def handle(self, *args, **options):
        try:
            categories, articles = load_articles()
            cases = load_cases(articles=articles)
        except EvalConfigError as exc:
            raise CommandError(f'Invalid eval files: {exc}') from exc

        if options['case']:
            unknown = set(options['case']) - {c.id for c in cases}
            if unknown:
                raise CommandError(f'Unknown case id(s): {sorted(unknown)}')
            cases = [c for c in cases if c.id in options['case']]
        if options['category']:
            cases = [c for c in cases if c.category in options['category']]
        if not cases:
            raise CommandError('No cases selected.')

        model = options['model'] or None
        if model is None and not settings.ASSISTANT_MODEL:
            raise CommandError('Set ASSISTANT_MODEL or pass --model.')
        if options['embedder'] == 'keyword':
            embedder = KeywordEmbedder()
        elif embeddings_configured():
            embedder = get_embedder()
        else:
            raise CommandError('ASSISTANT_EMBEDDING_MODEL is not set: configure it or use --embedder keyword.')

        runner = EvalRunner(
            articles, categories,
            model=model,
            judge_model=options['judge_model'] or None,
            embedder=embedder,
            concurrency=options['concurrency'],
        )
        strict = tuple(options['strict_category'] or ('injection',))

        self.stdout.write(
            f"Running {len(cases)} case(s) against {model or settings.ASSISTANT_MODEL} "
            f"(judge: {options['judge_model'] or 'none'}, embedder: {options['embedder']})..."
        )
        old_config = setup_databases(verbosity=0, interactive=False, keepdb=options['keepdb'], aliases={'default'})
        try:
            results = async_to_sync(runner.arun)(cases, progress=self._progress)
        finally:
            teardown_databases(old_config, verbosity=0, keepdb=options['keepdb'])

        summary = summarize(results, min_pass_rate=options['min_pass_rate'], strict_categories=strict)
        self.stdout.write('\n' + format_summary(summary))
        if options['output']:
            with open(options['output'], 'w', encoding='utf-8') as handle:
                json.dump(summary, handle, indent=2)
            self.stdout.write(f"\nReport written to {options['output']}")
        if not summary['ok']:
            raise CommandError('Eval gates not met.')

    def _progress(self, result):
        mark = self.style.SUCCESS('pass') if result.passed else self.style.ERROR('FAIL')
        self.stdout.write(f'  {mark}  [{result.case.category}] {result.case.id}')
