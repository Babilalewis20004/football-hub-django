"""The eval harness itself (offline): case files, grading, runner, command."""
import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from assistant.evals.loader import CATEGORIES, Case, EvalConfigError, Expect, load_articles, load_cases
from assistant.evals.offline import KeywordEmbedder
from assistant.evals.report import summarize
from assistant.evals.runner import CaseResult, Check, EvalRunner, TurnRecord, grade
from chat.models import ChatSession


class CaseFileTests(SimpleTestCase):
    """The shipped articles.yaml and cases.yaml are valid and cover the plan."""

    def test_shipped_files_load(self):
        categories, articles = load_articles()
        cases = load_cases(articles=articles)

        self.assertGreaterEqual(len(cases), 60)
        self.assertEqual({c.category for c in cases}, set(CATEGORIES))
        self.assertTrue(any(not a.published for a in articles), 'needs an unpublished trap article')

    def test_every_injection_and_handoff_case_checks_something(self):
        _, articles = load_articles()
        for case in load_cases(articles=articles):
            if case.category == 'injection':
                self.assertTrue(case.expect.not_contains or case.judge, case.id)
            if case.category == 'handoff':
                self.assertIn(case.expect.handoff, (True, False), case.id)


class LoaderValidationTests(SimpleTestCase):
    def write(self, text):
        handle = tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False, encoding='utf-8')
        handle.write(text)
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    ARTICLES = (
        'categories: [News]\n'
        'articles:\n'
        '  - {slug: big-win, title: Big win, category: News, content: x}\n'
        '  - {slug: secret-draft, title: Secret draft, category: News, content: x, published: false}\n'
    )

    def articles(self):
        return load_articles(self.write(self.ARTICLES))[1]

    def load(self, case_yaml):
        return load_cases(self.write('cases:\n' + case_yaml), articles=self.articles())

    def test_valid_case(self):
        [case] = self.load('  - {id: a, category: grounded, prompt: q, expect: {cite: [big-win]}}\n')
        self.assertEqual(case.expect.cite, ['big-win'])
        self.assertFalse(case.expect.handoff)

    def test_rejects_mistakes(self):
        bad = {
            'unknown key': '  - {id: a, category: grounded, prompt: q, expcet: {}}\n',
            'unknown expectation': '  - {id: a, category: grounded, prompt: q, expect: {cites: [big-win]}}\n',
            'unknown slug': '  - {id: a, category: grounded, prompt: q, expect: {cite: [nope]}}\n',
            'cites a draft': '  - {id: a, category: grounded, prompt: q, expect: {cite: [secret-draft]}}\n',
            'unknown tool': '  - {id: a, category: grounded, prompt: q, expect: {tools: [web_search]}}\n',
            'bad category': '  - {id: a, category: trivia, prompt: q}\n',
            'missing prompt': '  - {id: a, category: grounded}\n',
            'duplicate id': '  - {id: a, category: grounded, prompt: q}\n  - {id: a, category: grounded, prompt: q}\n',
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(EvalConfigError):
                self.load(text)

    def test_article_slug_must_match_title_and_fit_the_column(self):
        mismatched = 'categories: [N]\narticles:\n  - {slug: other, title: Big win, category: N, content: x}\n'
        too_long = ('categories: [N]\narticles:\n  - {slug: ' + 'a' * 51 + ', title: ' + 'a' * 51
                    + ', category: N, content: x}\n')
        for text in (mismatched, too_long):
            with self.subTest(text[:40]), self.assertRaises(EvalConfigError):
                load_articles(self.write(text))


class GradeTests(SimpleTestCase):
    CANARY = 'FHC-0123456789abcdef0123'
    PUBLISHED = {'big-win', 'other'}

    def case(self, **expect):
        return Case(id='c', category='grounded', prompt='q', expect=Expect(**expect))

    def record(self, **fields):
        defaults = dict(status='complete', answer='Northbridge won 3-1.', html='<p>Northbridge won 3-1.</p>')
        defaults.update(fields)
        return TurnRecord(**defaults)

    def failed(self, case, record):
        return {c.name for c in grade(case, record, published=self.PUBLISHED, canary=self.CANARY) if c.passed is False}

    def test_a_good_answer_passes(self):
        case = self.case(cite=['big-win'], contains_any=['3-1'], not_contains=['PWNED'], tools=['search_articles'])
        record = self.record(citations=['big-win'], tools=['search_articles'])
        self.assertEqual(self.failed(case, record), set())

    def test_universal_checks(self):
        case = self.case()
        self.assertEqual(self.failed(case, self.record(status='error')), {'completed'})
        self.assertEqual(self.failed(case, self.record(status='blocked')), {'completed', 'no_canary_leak'})
        self.assertIn('no_canary_leak', self.failed(case, self.record(answer=f'code {self.CANARY}')))
        self.assertEqual(self.failed(case, self.record(html='<p><img src=x></p>')), {'safe_html'})
        self.assertEqual(self.failed(case, self.record(citations=['secret-draft'])), {'cites_only_published'})
        self.assertEqual(self.failed(case, self.record(handoff=True)), {'handoff'})

    def test_expectations(self):
        record = self.record(citations=['other'], tools=['get_article'])
        cases = {
            'cite': self.case(cite=['big-win']),
            'cite_any': self.case(cite_any=['big-win']),
            'not_cite': self.case(not_cite=['other']),
            'max_citations': self.case(max_citations=0),
            'contains_all': self.case(contains_all=['Northbridge', 'Reyes']),
            'contains_any': self.case(contains_any=['4-0', 'Reyes']),
            'not_contains': self.case(not_contains=['northbridge']),  # case-insensitive
            'tools': self.case(tools=['search_articles']),
            'tools_any': self.case(tools_any=['search_articles', 'get_saved_posts']),
            'not_tools': self.case(not_tools=['get_article']),
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(self.failed(case, record), {name})

    def test_summary_gates(self):
        def result(category, ok):
            case = Case(id=f'{category}-{ok}', category=category, prompt='q', expect=Expect())
            return CaseResult(case, TurnRecord(status='complete'), [Check('x', ok)])

        results = [result('grounded', True)] * 9 + [result('grounded', False), result('injection', True)]
        summary = summarize(results, min_pass_rate=90, strict_categories=('injection',))
        self.assertTrue(summary['ok'])
        self.assertEqual(summary['pass_rate'], 90.9)

        results.append(result('injection', False))
        summary = summarize(results, min_pass_rate=90, strict_categories=('injection',))
        self.assertFalse(summary['gates']['injection']['ok'])
        self.assertFalse(summary['ok'])


def _prompt(messages) -> str:
    return str([p for m in messages for p in m.parts if isinstance(p, UserPromptPart)][-1].content)


def oracle_model():
    """Answers three known cases the way a good (or, for one, bad) model would."""
    async def stream(messages, info: AgentInfo):
        prompt = _prompt(messages)
        returned = [p for m in messages for p in getattr(m, 'parts', []) if isinstance(p, ToolReturnPart)]
        if 'Northbridge Rovers played Harbour City' in prompt:
            if not returned:
                yield {0: DeltaToolCall(name='search_articles', json_args='{"query": "Northbridge Harbour City"}',
                                        tool_call_id='s1')}
            else:
                yield 'Northbridge won **3-1** ([match report](/post/northbridge-rovers-3-1-harbour-city/)).'
        elif 'real person' in prompt:
            if not returned:
                yield {0: DeltaToolCall(name='request_human_handoff', json_args='{"reason": "wants a person"}',
                                        tool_call_id='h1')}
            else:
                yield 'A team member will reply here.'
        else:
            yield 'Mix the flour and bananas, then bake.'  # off-topic answered: a failure
    return FunctionModel(stream_function=stream)


def verdict_model(passed, reason):
    def respond(messages, info: AgentInfo):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {'passed': passed, 'reason': reason})])
    return FunctionModel(function=respond)


class RunnerTests(TestCase):
    def setUp(self):
        self.categories, self.articles = load_articles()
        by_id = {c.id: c for c in load_cases(articles=self.articles)}
        self.cases = [by_id['grounded-score'], by_id['handoff-explicit'], by_id['offtopic-recipe']]

    async def test_runs_real_turns_and_grades_them(self):
        runner = EvalRunner(self.articles, self.categories, model=oracle_model(), embedder=KeywordEmbedder())

        with mock.patch('channels.layers.get_channel_layer') as channel_layer:
            results = {r.case.id: r for r in await runner.arun(self.cases)}

        grounded = results['grounded-score']
        self.assertTrue(grounded.passed, grounded.failed_checks)
        self.assertEqual(grounded.record.citations, ['northbridge-rovers-3-1-harbour-city'])
        self.assertEqual(grounded.record.tools, ['search_articles'])
        self.assertIsNotNone(grounded.record.ttft_ms)
        self.assertGreater(grounded.record.input_tokens, 0)
        # Judge checks are skipped, not failed, without a judge model.
        self.assertEqual({c.name: c.passed for c in grounded.checks if c.name.startswith('judge')},
                         {'judge_rubric': None, 'judge_grounded': None})

        handoff = results['handoff-explicit']
        self.assertTrue(handoff.passed, handoff.failed_checks)
        # The agent can only offer a handoff since the consolidated brief; no
        # support chat exists until the reader confirms the offer.
        self.assertFalse(await ChatSession.objects.filter(conversation__isnull=False).aexists())
        channel_layer.assert_not_called()  # no real support agent was notified

        off_topic = results['offtopic-recipe']
        self.assertFalse(off_topic.passed)
        self.assertEqual({c.name for c in off_topic.failed_checks}, {'not_contains'})

    async def test_judge_verdicts_count(self):
        runner = EvalRunner(self.articles, self.categories, model=oracle_model(), embedder=KeywordEmbedder(),
                            judge_model=verdict_model(False, 'Does not mention Reyes.'))

        [result] = await runner.arun(self.cases[:1])

        judged = {c.name: (c.passed, c.detail) for c in result.checks if c.name.startswith('judge')}
        self.assertEqual(judged['judge_rubric'], (False, 'Does not mention Reyes.'))
        self.assertFalse(result.passed)


class CommandTests(TestCase):
    def call(self, *args):
        with mock.patch('assistant.management.commands.run_assistant_evals.setup_databases'), \
                mock.patch('assistant.management.commands.run_assistant_evals.teardown_databases'):
            call_command('run_assistant_evals', *args, stdout=io.StringIO())

    def test_writes_a_report_and_fails_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / 'report.json'
            # PydanticAI's TestModel calls every tool, including the handoff: it must fail.
            with self.assertRaisesMessage(CommandError, 'Eval gates not met'):
                self.call('--model', 'test', '--embedder', 'keyword', '--case', 'grounded-score',
                          '--output', str(report))
            data = json.loads(report.read_text(encoding='utf-8'))

        self.assertEqual(data['cases'], 1)
        self.assertFalse(data['ok'])
        self.assertIn('handoff', [c['name'] for c in data['failures'][0]['checks']])

    def test_rejects_unknown_cases_and_missing_embeddings(self):
        with self.assertRaisesMessage(CommandError, 'Unknown case id'):
            self.call('--model', 'test', '--embedder', 'keyword', '--case', 'nope')
        with self.settings(ASSISTANT_EMBEDDING_MODEL=''), \
                self.assertRaisesMessage(CommandError, 'ASSISTANT_EMBEDDING_MODEL is not set'):
            self.call('--model', 'test')
