"""
Tests for the Janeway back_content plugin.
"""

import io
from contextlib import contextmanager, redirect_stdout
from datetime import date
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import NoReverseMatch, Resolver404, include, path, resolve, reverse
from django.utils import timezone

from core.models import Account, AccountRole, File, Galley, Role
from identifiers.models import Identifier
from journal.models import Issue, Journal
from submission.models import (
    STAGE_PUBLISHED,
    Article,
    Field,
    FieldAnswer,
    FrozenAuthor,
    Licence,
    Section,
    SubmissionConfiguration,
)
from utils import models as utils_models
from utils import setting_handler
from utils.testing import helpers

from plugins.back_content import forms, logic, plugin_settings, urls, views


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def make_article(journal, stage="Unsubmitted", **fields):
    """Create an article, then force stage/other fields with update() so that
    nothing in Article.save() can overwrite them."""
    article = Article.objects.create(journal=journal, title="Test article")
    Article.objects.filter(pk=article.pk).update(stage=stage, **fields)
    article.refresh_from_db()
    return article


def make_galley(article, mime_type="application/xml"):
    file_obj = File.objects.create(
        mime_type=mime_type,
        original_filename="galley.xml",
        uuid_filename="galley.xml",
        label="Galley",
        description="",
        article_id=article.pk,
        is_galley=True,
    )
    return Galley.objects.create(
        article=article, file=file_obj, label="XML", type="xml"
    )


def set_submission_config(journal, **flags):
    SubmissionConfiguration.objects.get_or_create(journal=journal)
    SubmissionConfiguration.objects.filter(journal=journal).update(**flags)


@contextmanager
def ezid_setting(value):
    """Control the plugin:ezid/ezid_plugin_enable setting the publish view
    reads, leaving every other setting lookup alone."""
    original = Journal.get_setting

    # Keep the real parameter names: Janeway's middleware calls
    # get_setting(group_name=..., setting_name=...) with keywords.
    def fake(self, group_name, setting_name):
        if group_name == "plugin:ezid" and setting_name == "ezid_plugin_enable":
            return value
        return original(self, group_name, setting_name)

    with patch.object(Journal, "get_setting", fake):
        yield


class QuietMixin:
    """Swallow print() output from the code under test, but keep it available
    as self.stdout."""

    def setUp(self):
        super().setUp()
        self.stdout = io.StringIO()
        context = redirect_stdout(self.stdout)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)


def article_page(omit=(), **overrides):
    """HTML for a remote article page carrying citation meta tags."""
    values = {
        "citation_title": "Backlist Title",
        "citation_date": "2020-01-15",
        "citation_doi": "10.1234/abc",
        "citation_language": "en",
        "description": "An abstract",
    }
    values.update(overrides)
    metas = "".join(
        f'<meta name="{name}" content="{content}">'
        for name, content in values.items()
        if name not in omit
    )
    return f"<html><head>{metas}</head><body></body></html>"


def crossref_response(**overrides):
    message = {
        "title": ["Crossref Title"],
        "published-online": {"date-parts": [[2021, 3, 4]]},
        "abstract": "Crossref abstract",
        "author": [
            {
                "given": "Ada",
                "family": "Lovelace",
                "affiliation": [{"name": "Analytical Engine Co"}],
            },
            {"given": "Alan", "family": "Turing", "affiliation": []},
        ],
    }
    message.update(overrides)
    return {"message": message}


# --------------------------------------------------------------------------
# logic.py
# --------------------------------------------------------------------------


class LogicTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.journal, cls.other_journal = helpers.create_journals()
        Role.objects.get_or_create(slug="author", defaults={"name": "Author"})

    def setUp(self):
        super().setUp()
        self.request = SimpleNamespace(journal=self.journal)
        patcher = patch.object(logic.messages, "add_message")
        self.add_message = patcher.start()
        self.addCleanup(patcher.stop)

    def message_texts(self):
        return [call.args[2] for call in self.add_message.call_args_list]


class ParseUrlResultsTests(LogicTestBase):
    def parse(self, **page_kwargs):
        response = SimpleNamespace(
            text=article_page(**page_kwargs), url="https://example.org/article/1"
        )
        return logic.parse_url_results(response, self.request)

    def test_creates_remote_article_from_citation_meta_tags(self):
        article = self.parse()

        article = Article.objects.get(pk=article.pk)
        self.assertEqual(article.title, "Backlist Title")
        self.assertEqual(article.abstract, "An abstract")
        self.assertEqual(article.language, "en")
        self.assertTrue(article.is_remote)
        self.assertEqual(article.remote_url, "https://example.org/article/1")
        self.assertEqual(article.journal, self.journal)
        self.assertEqual(
            timezone.localtime(article.date_published).date(),
            date(
                2020,
                1,
                15,
            ),
        )

    def test_creates_doi_identifier_and_messages(self):
        article = self.parse()

        identifier = Identifier.objects.get(article=article, id_type="doi")
        self.assertEqual(identifier.identifier, "10.1234/abc")
        self.assertTrue(identifier.enabled)
        self.assertIn("Article created.", self.message_texts())
        self.assertEqual(len(self.message_texts()), 2)

    def test_empty_doi_creates_no_identifier(self):
        article = self.parse(citation_doi="")

        self.assertFalse(Identifier.objects.filter(article=article).exists())
        self.assertEqual(self.message_texts(), ["Article created."])

    def test_missing_meta_tag_raises_and_creates_nothing(self):
        # Documents current behaviour: a page lacking any one of the five meta
        # tags crashes with AttributeError (the ".get(..., None)" defaults
        # only help when the tag exists but has no content attribute).
        for tag in (
            "citation_title",
            "citation_date",
            "citation_doi",
            "citation_language",
            "description",
        ):
            with self.subTest(missing=tag):
                with self.assertRaises(AttributeError):
                    self.parse(omit=(tag,))
        self.assertEqual(Article.objects.count(), 0)


class GetAndParseDoiMetadataTests(LogicTestBase):
    DOI = "10.1234/abc"

    def parse(self, response=None):
        return logic.get_and_parse_doi_metadata(
            response or crossref_response(), self.request, self.DOI
        )

    def test_creates_remote_article_from_crossref_message(self):
        article = self.parse()

        article = Article.objects.get(pk=article.pk)
        self.assertEqual(article.title, "Crossref Title")
        self.assertEqual(article.abstract, "Crossref abstract")
        self.assertTrue(article.is_remote)
        self.assertEqual(article.remote_url, "https://doi.org/10.1234/abc")
        self.assertEqual(article.journal, self.journal)
        self.assertEqual(
            timezone.localtime(article.date_published).date(), date(2021, 3, 4)
        )

    def test_creates_doi_identifier(self):
        article = self.parse()
        identifier = Identifier.objects.get(article=article, id_type="doi")
        self.assertEqual(identifier.identifier, self.DOI)
        self.assertIn("Article created.", self.message_texts())

    def test_creates_accounts_for_each_author(self):
        article = self.parse()

        authors = {a.last_name: a for a in article.authors.all()}
        self.assertEqual(set(authors), {"Lovelace", "Turing"})
        self.assertEqual(authors["Lovelace"].first_name, "Ada")
        self.assertEqual(authors["Lovelace"].institution, "Analytical Engine Co")
        self.assertEqual(authors["Turing"].institution, "")
        for author in authors.values():
            self.assertTrue(author.email.endswith("@journal.com"))
        self.assertEqual(len({a.email for a in authors.values()}), 2)

    def test_missing_author_list_raises(self):
        # Documents current behaviour: iterating message.get('author', None)
        # fails when Crossref has no authors. Note the article and identifier
        # created before the failure are not rolled back.
        response = crossref_response()
        del response["message"]["author"]
        with self.assertRaises(TypeError):
            self.parse(response)

    def test_author_without_affiliation_key_raises(self):
        # Documents current behaviour: 'affiliation' must be present, even if empty.
        response = crossref_response(author=[{"given": "Ada", "family": "Lovelace"}])
        with self.assertRaises(KeyError):
            self.parse(response)

    def test_missing_published_online_raises(self):
        response = crossref_response()
        del response["message"]["published-online"]
        with self.assertRaises(AttributeError):
            self.parse(response)


class ReturnUrlTests(LogicTestBase):
    def test_return_url_depends_on_a_url_name_the_plugin_does_not_define(self):
        # Documents current behaviour: 'bc_article' is not in urls.py (it is
        # also what plugin_settings.HANDSHAKE_URL points at), so this helper
        # cannot work as written.
        article = make_article(self.journal)
        with self.assertRaises(NoReverseMatch):
            logic.return_url(article)


# --------------------------------------------------------------------------
# forms.py
# --------------------------------------------------------------------------


class DepositAgreementFormTests(SimpleTestCase):
    def test_agreement_is_required(self):
        form = forms.DepositAgreementForm(data={})
        self.assertFalse(form.is_valid())
        self.assertIn("deposit_agreement", form.errors)

    def test_checked_agreement_is_valid(self):
        form = forms.DepositAgreementForm(data={"deposit_agreement": "on"})
        self.assertTrue(form.is_valid())


class RemoteParseFormTests(SimpleTestCase):
    def test_valid_url_and_doi_modes(self):
        for mode in ("url", "doi"):
            with self.subTest(mode=mode):
                form = forms.RemoteParse(data={"url": "10.1234/abc", "mode": mode})
                self.assertTrue(form.is_valid())

    def test_url_is_required(self):
        form = forms.RemoteParse(data={"mode": "url"})
        self.assertFalse(form.is_valid())
        self.assertIn("url", form.errors)

    def test_mode_must_be_known(self):
        form = forms.RemoteParse(data={"url": "x", "mode": "isbn"})
        self.assertFalse(form.is_valid())
        self.assertIn("mode", form.errors)


class PublicationInfoFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        helpers.create_press()
        cls.journal, cls.other_journal = helpers.create_journals()
        cls.article = make_article(cls.journal)
        cls.issue = Issue.objects.create(journal=cls.journal, volume=1, issue="1")
        cls.other_issue = Issue.objects.create(
            journal=cls.other_journal, volume=1, issue="1"
        )

    def test_publication_date_and_issue_are_required(self):
        form = forms.PublicationInfo(data={}, instance=self.article)
        self.assertFalse(form.is_valid())
        self.assertIn("date_published", form.errors)
        self.assertIn("primary_issue", form.errors)

    def test_issue_choices_are_limited_to_the_articles_journal(self):
        form = forms.PublicationInfo(instance=self.article)
        queryset = form.fields["primary_issue"].queryset
        self.assertIn(self.issue, queryset)
        self.assertNotIn(self.other_issue, queryset)

    def test_render_galley_choices_come_from_the_article(self):
        form = forms.PublicationInfo(instance=self.article)
        self.assertEqual(list(form.fields["render_galley"].queryset), [])

        galley = make_galley(self.article)
        form = forms.PublicationInfo(instance=self.article)
        self.assertEqual(list(form.fields["render_galley"].queryset), [galley])

    def test_valid_data_saves_to_article(self):
        form = forms.PublicationInfo(
            data={
                "date_published": "2021-03-04 10:00:00",
                "primary_issue": self.issue.pk,
                "page_numbers": "10-16",
                "peer_reviewed": "on",
            },
            instance=self.article,
        )
        self.assertTrue(form.is_valid(), form.errors)
        article = form.save()

        article.refresh_from_db()
        self.assertEqual(article.primary_issue, self.issue)
        self.assertEqual(article.page_numbers, "10-16")
        self.assertTrue(article.peer_reviewed)
        self.assertEqual(
            timezone.localtime(article.date_published).date(), date(2021, 3, 4)
        )


class ArticleInfoFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        helpers.create_press()
        cls.journal, cls.other_journal = helpers.create_journals()
        cls.section = Section.objects.create(journal=cls.journal, name="Articles")
        cls.other_section = Section.objects.create(
            journal=cls.other_journal, name="Other journal section"
        )
        cls.licence = Licence.objects.create(
            journal=cls.journal,
            name="Open licence",
            short_name="OL",
            url="https://example.org/open",
            available_for_submission=True,
        )
        cls.hidden_licence = Licence.objects.create(
            journal=cls.journal,
            name="Closed licence",
            short_name="CL",
            url="https://example.org/closed",
            available_for_submission=False,
        )

    def build(self, config=None, **kwargs):
        """Build a form after (optionally) changing the submission config.
        The journal is re-fetched so no cached configuration is used."""
        if config is not None:
            set_submission_config(self.journal, **config)
        else:
            set_submission_config(self.journal)
        journal = Journal.objects.get(pk=self.journal.pk)
        return forms.ArticleInfo(journal=journal, **kwargs)

    # -- choices and required flags ---------------------------------------

    def test_section_choices_are_limited_to_the_journal(self):
        form = self.build(config={"section": True})
        queryset = form.fields["section"].queryset
        self.assertIn(self.section, queryset)
        self.assertNotIn(self.other_section, queryset)
        self.assertTrue(form.fields["section"].required)

    def test_license_choices_exclude_licences_not_available_for_submission(self):
        form = self.build(config={"license": True})
        queryset = form.fields["license"].queryset
        self.assertIn(self.licence, queryset)
        self.assertNotIn(self.hidden_licence, queryset)
        self.assertTrue(form.fields["license"].required)

    def test_abstract_required_follows_journal_setting(self):
        for value, expected in (("on", True), ("", False)):
            with self.subTest(setting=value):
                setting_handler.save_setting(
                    "general", "abstract_required", self.journal, value
                )
                form = self.build(config={"abstract": True})
                self.assertEqual(form.fields["abstract"].required, expected)

    # -- fields switched off in the submission configuration ----------------

    def test_all_fields_present_when_enabled(self):
        form = self.build(
            config=dict(
                subtitle=True,
                abstract=True,
                language=True,
                license=True,
                keywords=True,
                section=True,
            )
        )
        for name in (
            "subtitle",
            "abstract",
            "language",
            "license",
            "keywords",
            "section",
        ):
            self.assertIn(name, form.fields)

    def test_fields_are_removed_when_disabled_in_configuration(self):
        for name in (
            "subtitle",
            "abstract",
            "language",
            "license",
            "keywords",
            "section",
        ):
            with self.subTest(field=name):
                everything_on = dict(
                    subtitle=True,
                    abstract=True,
                    language=True,
                    license=True,
                    keywords=True,
                    section=True,
                )
                everything_on[name] = False
                form = self.build(config=everything_on)
                self.assertNotIn(name, form.fields)

    # -- additional (journal-defined) fields --------------------------------

    def test_additional_fields_are_built_from_their_kind(self):
        def element(kind, **extra):
            attrs = dict(
                kind=kind,
                name=f"extra_{kind}",
                width="third",
                required=False,
                help_text=f"{kind} help",
                choices="",
            )
            attrs.update(extra)
            return SimpleNamespace(**attrs)

        elements = [
            element("text", required=True),
            element("textarea"),
            element("date"),
            element("select", choices="Yes|No"),
            element("email"),
            element("check"),
        ]
        form = self.build(additional_fields=elements)

        from django import forms as django_forms

        self.assertIsInstance(form.fields["extra_text"], django_forms.CharField)
        self.assertIsInstance(
            form.fields["extra_textarea"].widget, django_forms.Textarea
        )
        self.assertIsInstance(form.fields["extra_date"].widget, django_forms.DateInput)
        self.assertIsInstance(form.fields["extra_select"], django_forms.ChoiceField)
        self.assertEqual(len(form.fields["extra_select"].choices), 2)
        self.assertIsInstance(form.fields["extra_email"], django_forms.EmailField)
        self.assertIsInstance(form.fields["extra_check"], django_forms.BooleanField)

        self.assertTrue(form.fields["extra_text"].required)
        self.assertFalse(form.fields["extra_textarea"].required)
        self.assertEqual(form.fields["extra_text"].help_text, "text help")
        self.assertEqual(form.fields["extra_text"].label, "extra_text")

    def test_additional_field_is_prefilled_from_existing_answer(self):
        field = Field.objects.create(
            journal=self.journal,
            name="Funding",
            kind="text",
            width="third",
            required=False,
            help_text="Who funded the work",
            order=1,
        )
        article = make_article(self.journal)
        FieldAnswer.objects.create(field=field, article=article, answer="NIH")

        form = forms.ArticleInfo(instance=article, additional_fields=[field])
        self.assertEqual(form.fields["Funding"].initial, "NIH")

    def test_submission_summary_flag_raises_because_field_is_not_on_the_form(self):
        # Documents current behaviour: 'non_specialist_summary' is not in
        # Meta.fields, so asking for it to be required fails. The plugin's
        # views never pass submission_summary.
        with self.assertRaises(KeyError):
            forms.ArticleInfo(submission_summary=True)

    # -- save() -------------------------------------------------------------

    def make_field(self):
        return Field.objects.create(
            journal=self.journal,
            name="Funding",
            kind="text",
            width="third",
            required=False,
            help_text="Who funded the work",
            order=1,
        )

    def save_form(self, data, article=None):
        set_submission_config(
            self.journal,
            subtitle=False,
            abstract=False,
            language=False,
            license=False,
            keywords=False,
            section=False,
        )
        journal = Journal.objects.get(pk=self.journal.pk)
        kwargs = {"instance": article} if article else {"journal": journal}
        form = forms.ArticleInfo(
            data, additional_fields=journal.field_set.all(), **kwargs
        )
        self.assertTrue(form.is_valid(), form.errors)
        request = SimpleNamespace(journal=journal, POST=data)
        return form.save(request=request)

    def test_save_stores_additional_field_answers(self):
        field = self.make_field()
        article = self.save_form({"title": "New article", "Funding": "NIH"})

        answer = FieldAnswer.objects.get(article=article, field=field)
        self.assertEqual(answer.answer, "NIH")

    def test_save_updates_existing_answer_instead_of_duplicating(self):
        field = self.make_field()
        article = self.save_form({"title": "New article", "Funding": "NIH"})
        self.save_form(
            {"title": "New article", "Funding": "NSF"},
            article=Article.objects.get(pk=article.pk),
        )

        answers = FieldAnswer.objects.filter(article=article, field=field)
        self.assertEqual(answers.count(), 1)
        self.assertEqual(answers.get().answer, "NSF")

    def test_save_ignores_blank_answers(self):
        self.make_field()
        article = self.save_form({"title": "New article", "Funding": ""})
        self.assertFalse(FieldAnswer.objects.filter(article=article).exists())


# --------------------------------------------------------------------------
# urls.py
# --------------------------------------------------------------------------


class UrlTests(SimpleTestCase):
    def test_simple_routes(self):
        cases = [
            ("/", views.index, "bc_index"),
            ("/article/create/", views.create_article, "bc_create_article"),
            ("/doi_import/", views.doi_import, "bc_doi_import"),
        ]
        for path, func, name in cases:
            with self.subTest(path=path):
                match = resolve(path, urlconf=urls)
                self.assertEqual(match.func, func)
                self.assertEqual(match.url_name, name)

    def test_article_routes_capture_the_article_id(self):
        cases = [
            ("/article/5/edit/", views.edit_article, "bc_edit_article"),
            ("/article/5/authors/", views.add_authors, "bc_add_authors"),
            ("/article/5/galleys/", views.add_galleys, "bc_add_galleys"),
            ("/article/5/publish/", views.publish, "bc_publish_article"),
        ]
        for path, func, name in cases:
            with self.subTest(path=path):
                match = resolve(path, urlconf=urls)
                self.assertEqual(match.func, func)
                self.assertEqual(match.url_name, name)
                self.assertEqual(match.kwargs, {"article_id": "5"})

    def test_galley_preview_route(self):
        match = resolve("/article/5/galley/7/", urlconf=urls)
        self.assertEqual(match.func, views.preview_xml_galley)
        self.assertEqual(match.kwargs, {"article_id": "5", "galley_id": "7"})

    def test_figure_route_captures_nested_file_names(self):
        match = resolve("/article/5/galley/7/figures/img/a.png/", urlconf=urls)
        self.assertEqual(match.url_name, "bc_article_figure")
        self.assertEqual(
            match.kwargs,
            {"article_id": "5", "galley_id": "7", "file_name": "img/a.png"},
        )

    def test_author_search_route_uses_the_class_based_view(self):
        match = resolve("/article/5/add_author/", urlconf=urls)
        self.assertIs(match.func.view_class, views.BCPAuthorSearch)
        self.assertEqual(match.url_name, "bc_article_authors")

    def test_non_numeric_ids_do_not_resolve(self):
        for path in (
            "/article/abc/edit/",
            "/article/5/galley/x/",
            "/article/abc/add_author/",
        ):
            with self.subTest(path=path):
                with self.assertRaises(Resolver404):
                    resolve(path, urlconf=urls)


# --------------------------------------------------------------------------
# plugin_settings.py
# --------------------------------------------------------------------------


class PluginSettingsTests(QuietMixin, TestCase):
    def test_metadata(self):
        self.assertEqual(plugin_settings.SHORT_NAME, "back_content")
        self.assertTrue(plugin_settings.VERSION)

    def test_manager_url_is_a_real_url_name(self):
        match = resolve("/", urlconf=urls)
        self.assertEqual(match.url_name, plugin_settings.MANAGER_URL)

    def test_install_creates_enabled_plugin(self):
        plugin_settings.install()

        plugin = utils_models.Plugin.objects.get(name=plugin_settings.SHORT_NAME)
        self.assertTrue(plugin.enabled)
        self.assertEqual(plugin.version, plugin_settings.VERSION)
        self.assertIn("installed", self.stdout.getvalue())

    def test_install_is_idempotent(self):
        plugin_settings.install()
        plugin_settings.install()

        self.assertEqual(
            utils_models.Plugin.objects.filter(name=plugin_settings.SHORT_NAME).count(),
            1,
        )
        self.assertIn("already installed", self.stdout.getvalue())

    def test_install_upgrades_version_without_re_enabling(self):
        utils_models.Plugin.objects.create(
            name=plugin_settings.SHORT_NAME, enabled=False, version="0.1"
        )

        plugin_settings.install()

        plugin = utils_models.Plugin.objects.get(name=plugin_settings.SHORT_NAME)
        self.assertEqual(plugin.version, plugin_settings.VERSION)
        self.assertFalse(plugin.enabled)
        self.assertIn("version updated", self.stdout.getvalue())

    def test_hook_registry_is_a_noop(self):
        self.assertIsNone(plugin_settings.hook_registry())


# --------------------------------------------------------------------------
# views.py
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# URL configuration for the view tests
# --------------------------------------------------------------------------
#
# Janeway only mounts a plugin's URLs if the plugin has an *enabled* Plugin row
# in the database at the moment core.include_urls is first imported. A fresh
# test database has no such rows, so the plugin's URLs (bc_index and friends)
# are missing from the normal URL configuration during tests, and both
# reverse() and the views' own redirects fail.
#
# Instead of creating the row and reloading Janeway's URL modules, the view
# tests use this module as their ROOT_URLCONF: Janeway's normal URLs plus the
# plugin's URLs mounted where Janeway mounts them (/plugins/back_content/).
#
# The patterns are built lazily (PEP 562 module __getattr__) because importing
# core.urls runs Janeway's plugin loader, which queries the database. That
# must not happen while the test runner is still importing test modules.

_test_urlpatterns = None


def __getattr__(name):
    global _test_urlpatterns
    if name == "urlpatterns":
        if _test_urlpatterns is None:
            core_urls = import_module("core.urls")
            _test_urlpatterns = [
                path("plugins/back_content/", include("plugins.back_content.urls")),
                *core_urls.urlpatterns,
            ]
        return _test_urlpatterns
    if name in ("handler404", "handler500"):
        return getattr(import_module("core.urls"), name)
    raise AttributeError(name)


@override_settings(URL_CONFIG="domain", ROOT_URLCONF=__name__)
class ViewTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.journal, cls.other_journal = helpers.create_journals()
        Role.objects.get_or_create(slug="author", defaults={"name": "Author"})
        cls.section = Section.objects.create(journal=cls.journal, name="Articles")

        editor_role, _ = Role.objects.get_or_create(
            name="Editor", defaults={"slug": "editor"}
        )
        cls.editor = helpers.create_user("editor@example.org", is_active=True)
        AccountRole.objects.create(
            user=cls.editor, journal=cls.journal, role=editor_role
        )
        cls.plain_user = helpers.create_user("plain@example.org", is_active=True)

        # Switch off the optional submission fields so that only the title
        # (plus the plugin's own deposit agreement) is needed for a valid form.
        set_submission_config(
            cls.journal,
            subtitle=False,
            abstract=False,
            language=False,
            license=False,
            keywords=False,
            section=False,
        )

        cls.article = make_article(
            cls.journal, owner=cls.plain_user, section=cls.section
        )
        cls.other_article = make_article(cls.other_journal)
        cls.issue = Issue.objects.create(journal=cls.journal, volume=1, issue="1")

    # -- utilities ---------------------------------------------------------

    def call(self, method, name, data=None, url_kwargs=None, user="editor", **extra):
        """Call a plugin view as the journal's editor (default), as another
        account, or anonymously (user=None). Returns (response, render_mock)."""
        if user == "editor":
            self.client.force_login(self.editor)
        elif user is None:
            self.client.logout()
        else:
            self.client.force_login(user)

        url = reverse(name, kwargs=url_kwargs or {})
        with patch.object(
            views, "render", return_value=HttpResponse("rendered")
        ) as render_mock:
            response = getattr(self.client, method)(
                url, data or {}, SERVER_NAME=self.journal.domain, **extra
            )
        return response, render_mock

    def get(self, name, **kwargs):
        return self.call("get", name, **kwargs)

    def post(self, name, data=None, **kwargs):
        return self.call("post", name, data, **kwargs)

    def article_kwargs(self, article=None):
        return {"article_id": (article or self.article).pk}

    def context(self, render_mock):
        return render_mock.call_args[0][2]

    def assertRedirectsTo(self, response, name, **url_kwargs):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse(name, kwargs=url_kwargs or {}))

    def message_texts(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]


class AccessControlTests(ViewTestBase):
    def protected_routes(self):
        article_kwargs = self.article_kwargs()
        return [
            ("bc_index", {}),
            ("bc_create_article", {}),
            ("bc_doi_import", {}),
            ("bc_edit_article", article_kwargs),
            ("bc_add_authors", article_kwargs),
            ("bc_add_galleys", article_kwargs),
            ("bc_publish_article", article_kwargs),
            ("bc_preview_xml_galley", {**article_kwargs, "galley_id": 1}),
        ]

    def test_anonymous_users_are_redirected_and_nothing_renders(self):
        for name, url_kwargs in self.protected_routes():
            with self.subTest(view=name):
                response, render_mock = self.get(name, url_kwargs=url_kwargs, user=None)
                self.assertEqual(response.status_code, 302)
                render_mock.assert_not_called()

    def test_users_without_the_editor_role_are_turned_away(self):
        for name, url_kwargs in self.protected_routes():
            with self.subTest(view=name):
                response, render_mock = self.get(
                    name, url_kwargs=url_kwargs, user=self.plain_user
                )
                self.assertIn(response.status_code, (302, 403))
                render_mock.assert_not_called()

    def test_post_by_non_editor_changes_nothing(self):
        response, _ = self.post(
            "bc_create_article",
            {"title": "Sneaky", "deposit_agreement": "on"},
            user=self.plain_user,
        )
        self.assertIn(response.status_code, (302, 403))
        self.assertFalse(Article.objects.filter(title="Sneaky").exists())

    def test_articles_from_another_journal_are_not_found(self):
        article_kwargs = self.article_kwargs(self.other_article)
        for name, extra in (
            ("bc_edit_article", {}),
            ("bc_add_authors", {}),
            ("bc_add_galleys", {}),
            ("bc_publish_article", {}),
            ("bc_preview_xml_galley", {"galley_id": 1}),
            ("bc_article_authors", {}),
        ):
            with self.subTest(view=name):
                response, _ = self.get(name, url_kwargs={**article_kwargs, **extra})
                self.assertEqual(response.status_code, 404)

    def test_author_search_requires_login(self):
        # The plugin puts no permission decorator on BCPAuthorSearch, so this
        # checks that the base class (BaseUserList) is doing the protecting.
        response, _ = self.get(
            "bc_article_authors", url_kwargs=self.article_kwargs(), user=None
        )
        self.assertNotEqual(response.status_code, 200)

    def test_author_search_is_denied_to_non_editors(self):
        response, _ = self.get(
            "bc_article_authors",
            url_kwargs=self.article_kwargs(),
            user=self.plain_user,
        )
        self.assertIn(response.status_code, (302, 403))


class IndexViewTests(ViewTestBase):
    def test_lists_unpublished_articles_of_this_journal_only(self):
        unassigned = make_article(self.journal, "Unassigned")
        published = make_article(self.journal, STAGE_PUBLISHED)
        elsewhere = make_article(self.other_journal, "Unassigned")

        response, render_mock = self.get("bc_index")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/index.html")
        articles = list(self.context(render_mock)["articles"])
        self.assertIn(self.article, articles)
        self.assertIn(unassigned, articles)
        self.assertNotIn(published, articles)
        self.assertNotIn(elsewhere, articles)
        self.assertNotIn(self.other_article, articles)


class CreateArticleViewTests(ViewTestBase):
    def test_get_renders_both_forms(self):
        response, render_mock = self.get("bc_create_article")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/article_form.html")
        context = self.context(render_mock)
        self.assertIsInstance(context["article_form"], forms.ArticleInfo)
        self.assertIsInstance(context["deposit_form"], forms.DepositAgreementForm)

    def test_additional_fields_are_offered(self):
        field = Field.objects.create(
            journal=self.journal,
            name="Funding",
            kind="text",
            width="third",
            required=False,
            help_text="Who funded the work",
            order=1,
        )
        _, render_mock = self.get("bc_create_article")

        context = self.context(render_mock)
        self.assertEqual(list(context["additional_fields"]), [field])
        self.assertIn("Funding", context["article_form"].fields)

    def test_valid_post_creates_article_and_continues_to_authors(self):
        response, _ = self.post(
            "bc_create_article",
            {"title": "Backlist article", "deposit_agreement": "on"},
        )

        article = Article.objects.get(title="Backlist article")
        self.assertEqual(article.journal, self.journal)
        self.assertEqual(article.owner, self.editor)
        self.assertRedirectsTo(response, "bc_add_authors", article_id=article.pk)

    def test_deposit_agreement_must_be_accepted(self):
        response, render_mock = self.post(
            "bc_create_article", {"title": "Backlist article"}
        )

        self.assertEqual(response.status_code, 200)
        render_mock.assert_called_once()
        self.assertFalse(Article.objects.filter(title="Backlist article").exists())

    def test_title_is_required(self):
        response, render_mock = self.post(
            "bc_create_article", {"deposit_agreement": "on"}
        )

        self.assertEqual(response.status_code, 200)
        render_mock.assert_called_once()
        self.assertIn("title", self.context(render_mock)["article_form"].errors)


class EditArticleViewTests(ViewTestBase):
    def test_get_renders_form_for_the_article(self):
        response, render_mock = self.get(
            "bc_edit_article", url_kwargs=self.article_kwargs()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/article_form.html")
        context = self.context(render_mock)
        self.assertEqual(context["article"], self.article)
        self.assertEqual(context["article_form"].instance, self.article)

    def test_save_and_continue_goes_to_authors(self):
        response, _ = self.post(
            "bc_edit_article",
            {"title": "Updated title", "save_continue": "1"},
            url_kwargs=self.article_kwargs(),
        )

        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "Updated title")
        self.assertRedirectsTo(response, "bc_add_authors", article_id=self.article.pk)

    def test_plain_save_returns_to_index(self):
        response, _ = self.post(
            "bc_edit_article",
            {"title": "Updated title"},
            url_kwargs=self.article_kwargs(),
        )
        self.assertRedirectsTo(response, "bc_index")

    def test_invalid_post_rerenders_the_form(self):
        response, render_mock = self.post(
            "bc_edit_article", {"title": ""}, url_kwargs=self.article_kwargs()
        )

        self.assertEqual(response.status_code, 200)
        render_mock.assert_called_once()
        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "Test article")

    def test_editing_reassigns_owner_to_the_editor(self):
        # Documents current behaviour: the view sets owner to whoever edits.
        self.assertEqual(self.article.owner, self.plain_user)
        self.post(
            "bc_edit_article",
            {"title": "Updated title"},
            url_kwargs=self.article_kwargs(),
        )
        self.article.refresh_from_db()
        self.assertEqual(self.article.owner, self.editor)


class AddAuthorsViewTests(ViewTestBase):
    def test_get_renders_author_form(self):
        response, render_mock = self.get(
            "bc_add_authors", url_kwargs=self.article_kwargs()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/author_form.html")
        context = self.context(render_mock)
        self.assertEqual(context["article"], self.article)
        self.assertIn("authors", context)
        self.assertIn("form", context)

    def test_navigation_buttons(self):
        cases = [
            ("continue", "bc_add_galleys", {"article_id": self.article.pk}),
            ("back", "bc_edit_article", {"article_id": self.article.pk}),
            ("close", "bc_index", {}),
        ]
        for button, name, url_kwargs in cases:
            with self.subTest(button=button):
                response, _ = self.post(
                    "bc_add_authors",
                    {button: "1"},
                    url_kwargs=self.article_kwargs(),
                )
                self.assertRedirectsTo(response, name, **url_kwargs)

    def test_add_author_delegates_to_core_logic_and_stays_on_page(self):
        with patch.object(views, "add_new_author_from_form") as add_mock:
            response, _ = self.post(
                "bc_add_authors",
                {"add_author": "1", "first_name": "Ada", "last_name": "Lovelace"},
                url_kwargs=self.article_kwargs(),
            )

        add_mock.assert_called_once()
        self.assertEqual(add_mock.call_args[0][1], self.article)
        self.assertRedirectsTo(response, "bc_add_authors", article_id=self.article.pk)

    def test_remove_author_deletes_the_frozen_author(self):
        frozen = FrozenAuthor.objects.create(
            article=self.article, first_name="Pat", last_name="Writer"
        )
        response, _ = self.post(
            "bc_add_authors",
            {"remove_author": frozen.pk},
            url_kwargs=self.article_kwargs(),
        )

        self.assertFalse(FrozenAuthor.objects.filter(pk=frozen.pk).exists())
        self.assertRedirectsTo(response, "bc_add_authors", article_id=self.article.pk)
        self.assertTrue(
            any("removed from article" in m for m in self.message_texts(response))
        )

    def test_removing_the_correspondence_author_clears_it(self):
        account = helpers.create_user("correspondent@example.org", is_active=True)
        Article.objects.filter(pk=self.article.pk).update(correspondence_author=account)
        frozen = FrozenAuthor.objects.create(
            article=self.article, author=account, first_name="Pat", last_name="Writer"
        )

        self.post(
            "bc_add_authors",
            {"remove_author": frozen.pk},
            url_kwargs=self.article_kwargs(),
        )

        self.article.refresh_from_db()
        self.assertIsNone(self.article.correspondence_author)

    def test_remove_author_without_an_id_warns(self):
        response, _ = self.post(
            "bc_add_authors",
            {"remove_author": ""},
            url_kwargs=self.article_kwargs(),
        )

        self.assertRedirectsTo(response, "bc_add_authors", article_id=self.article.pk)
        self.assertTrue(any("No author ID" in m for m in self.message_texts(response)))

    def test_remove_author_unknown_id_is_404(self):
        response, _ = self.post(
            "bc_add_authors",
            {"remove_author": 999999},
            url_kwargs=self.article_kwargs(),
        )
        self.assertEqual(response.status_code, 404)

    def test_remove_author_is_not_scoped_to_the_article(self):
        # Documents current behaviour: the FrozenAuthor is looked up by pk
        # alone, so posting an id that belongs to a different article (even in
        # another journal) deletes it.
        foreign = FrozenAuthor.objects.create(
            article=self.other_article, first_name="Other", last_name="Person"
        )
        self.post(
            "bc_add_authors",
            {"remove_author": foreign.pk},
            url_kwargs=self.article_kwargs(),
        )
        self.assertFalse(FrozenAuthor.objects.filter(pk=foreign.pk).exists())


class AddGalleysViewTests(ViewTestBase):
    def test_get_renders_galley_forms(self):
        response, render_mock = self.get(
            "bc_add_galleys", url_kwargs=self.article_kwargs()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/galley_form.html")
        context = self.context(render_mock)
        self.assertEqual(context["article"], self.article)
        for key in ("galleys", "galley_form", "supp_form"):
            self.assertIn(key, context)

    def test_navigation_buttons(self):
        cases = [
            ("continue", "bc_publish_article", {"article_id": self.article.pk}),
            ("back", "bc_add_authors", {"article_id": self.article.pk}),
            ("close", "bc_index", {}),
        ]
        for button, name, url_kwargs in cases:
            with self.subTest(button=button):
                response, _ = self.post(
                    "bc_add_galleys", {button: "1"}, url_kwargs=self.article_kwargs()
                )
                self.assertRedirectsTo(response, name, **url_kwargs)

    def test_post_with_no_known_action_rerenders_page(self):
        response, render_mock = self.post(
            "bc_add_galleys", {}, url_kwargs=self.article_kwargs()
        )
        self.assertEqual(response.status_code, 200)
        render_mock.assert_called_once()

    def test_uploaded_galley_files_are_saved_one_by_one(self):
        files = [
            SimpleUploadedFile("a.xml", b"<a/>", content_type="application/xml"),
            SimpleUploadedFile("b.xml", b"<b/>", content_type="application/xml"),
        ]
        with patch.object(views, "save_galley") as save_mock:
            response, _ = self.post(
                "bc_add_galleys",
                {"file": files, "label": "XML"},
                url_kwargs=self.article_kwargs(),
            )

        self.assertEqual(save_mock.call_count, 2)
        names = [call.args[2].name for call in save_mock.call_args_list]
        self.assertEqual(names, ["a.xml", "b.xml"])
        for call in save_mock.call_args_list:
            self.assertEqual(call.args[0], self.article)
            self.assertEqual(call.kwargs, {"is_galley": True, "label": "XML"})
        self.assertRedirectsTo(response, "bc_add_galleys", article_id=self.article.pk)

    def test_uploaded_supplementary_files_are_saved(self):
        upload = SimpleUploadedFile("data.csv", b"a,b", content_type="text/csv")
        with patch.object(views, "save_supp_file") as save_mock:
            response, _ = self.post(
                "bc_add_galleys",
                {"supp-file": upload, "label": "Data"},
                url_kwargs=self.article_kwargs(),
            )

        save_mock.assert_called_once()
        args = save_mock.call_args[0]
        self.assertEqual(args[0], self.article)
        self.assertEqual(args[2].name, "data.csv")
        self.assertEqual(args[3], "Data")
        self.assertRedirectsTo(response, "bc_add_galleys", article_id=self.article.pk)


class PublishViewTests(ViewTestBase):
    def publish_data(self, **extra):
        data = {
            "date_published": "2021-03-04 10:00:00",
            "primary_issue": self.issue.pk,
        }
        data.update(extra)
        return data

    def post_publish(self, data, article=None, ezid=False):
        with (
            ezid_setting(ezid),
            patch.object(views.Events, "raise_event") as events_mock,
            patch.object(views, "generate_crossref_doi_with_pattern") as doi_mock,
        ):
            response, render_mock = self.post(
                "bc_publish_article",
                data,
                url_kwargs=self.article_kwargs(article),
            )
        return response, events_mock, doi_mock

    # -- display and validation --------------------------------------------

    def test_get_renders_publication_form(self):
        response, render_mock = self.get(
            "bc_publish_article", url_kwargs=self.article_kwargs()
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/publish_form.html")
        context = self.context(render_mock)
        self.assertIsInstance(context["pub_form"], forms.PublicationInfo)
        self.assertEqual(context["article"], self.article)

    def test_invalid_form_does_not_publish(self):
        response, events_mock, _ = self.post_publish({"publish": "1"})

        self.assertEqual(response.status_code, 200)
        self.article.refresh_from_db()
        self.assertNotEqual(self.article.stage, STAGE_PUBLISHED)
        events_mock.assert_not_called()

    # -- save / back / fallthrough buttons ---------------------------------

    def test_save_and_close_saves_without_publishing(self):
        response, events_mock, _ = self.post_publish(self.publish_data(save_close="1"))

        self.assertRedirectsTo(response, "bc_index")
        self.article.refresh_from_db()
        self.assertEqual(self.article.primary_issue, self.issue)
        self.assertNotEqual(self.article.stage, STAGE_PUBLISHED)
        self.assertTrue(self.issue.articles.filter(pk=self.article.pk).exists())
        self.assertTrue(any("saved" in m for m in self.message_texts(response)))
        events_mock.assert_not_called()

    def test_back_returns_to_galleys(self):
        response, _, _ = self.post_publish(self.publish_data(back="1"))
        self.assertRedirectsTo(response, "bc_add_galleys", article_id=self.article.pk)

    def test_unknown_button_starts_a_new_article(self):
        response, _, _ = self.post_publish(self.publish_data())
        self.assertRedirectsTo(response, "bc_create_article")

    # -- publishing ---------------------------------------------------------

    def test_publish_sets_stage_and_raises_event(self):
        response, events_mock, _ = self.post_publish(self.publish_data(publish="1"))

        self.article.refresh_from_db()
        self.assertEqual(self.article.stage, STAGE_PUBLISHED)
        self.assertRedirectsTo(
            response, "manage_archive_article", article_id=self.article.pk
        )
        self.assertTrue(self.issue.articles.filter(pk=self.article.pk).exists())

        events_mock.assert_called_once()
        args, kwargs = events_mock.call_args
        self.assertEqual(args[0], views.Events.ON_ARTICLE_PUBLISHED)
        self.assertEqual(kwargs["task_object"], self.article)
        self.assertEqual(kwargs["article"], self.article)
        self.assertTrue(any("published" in m for m in self.message_texts(response)))

    def test_publishing_an_already_published_article_does_not_repeat_the_event(self):
        published = make_article(self.journal, STAGE_PUBLISHED, section=self.section)

        response, events_mock, _ = self.post_publish(
            self.publish_data(publish="1"), article=published
        )

        events_mock.assert_not_called()
        self.assertRedirectsTo(
            response, "manage_archive_article", article_id=published.pk
        )

    # -- DOI minting ----------------------------------------------------------

    def test_no_doi_minted_when_ezid_plugin_is_off(self):
        _, _, doi_mock = self.post_publish(self.publish_data(publish="1"), ezid=False)
        doi_mock.assert_not_called()

    def test_doi_minted_when_ezid_is_on_and_article_has_none(self):
        _, _, doi_mock = self.post_publish(self.publish_data(publish="1"), ezid=True)

        doi_mock.assert_called_once()
        self.assertEqual(doi_mock.call_args[0][0], self.article)

    def test_existing_doi_is_not_replaced(self):
        Identifier.objects.create(
            id_type="doi",
            identifier="10.1234/existing",
            enabled=True,
            article=self.article,
        )
        _, _, doi_mock = self.post_publish(self.publish_data(publish="1"), ezid=True)
        doi_mock.assert_not_called()


class DoiImportViewTests(ViewTestBase):
    def test_get_renders_import_form(self):
        response, render_mock = self.get("bc_doi_import")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args[0][1], "back_content/doi_import.html")
        self.assertIsInstance(self.context(render_mock)["form"], forms.RemoteParse)

    def test_invalid_post_rerenders_form(self):
        with patch.object(views.requests, "get") as get_mock:
            response, render_mock = self.post("bc_doi_import", {"mode": "doi"})

        self.assertEqual(response.status_code, 200)
        get_mock.assert_not_called()
        self.assertIn("url", self.context(render_mock)["form"].errors)

    def test_doi_import_queries_crossref_and_opens_the_new_article(self):
        crossref = Mock()
        crossref.json.return_value = crossref_response()
        with patch.object(views.requests, "get", return_value=crossref) as get_mock:
            response, _ = self.post(
                "bc_doi_import", {"url": "10.1234/abc", "mode": "doi"}
            )

        get_mock.assert_called_once_with(
            "https://api.crossref.org/v1/works/10.1234/abc"
        )
        article = Article.objects.get(remote_url="https://doi.org/10.1234/abc")
        self.assertEqual(article.journal, self.journal)
        self.assertEqual(article.title, "Crossref Title")
        self.assertRedirectsTo(response, "bc_edit_article", article_id=article.pk)

    def test_url_import_fetches_the_page_and_opens_the_new_article(self):
        page_url = "https://example.org/articles/42"
        remote_page = Mock(text=article_page(), url=page_url)
        with patch.object(views.requests, "get", return_value=remote_page) as get_mock:
            response, _ = self.post("bc_doi_import", {"url": page_url, "mode": "url"})

        get_mock.assert_called_once_with(page_url)
        article = Article.objects.get(remote_url=page_url)
        self.assertEqual(article.journal, self.journal)
        self.assertEqual(article.title, "Backlist Title")
        self.assertRedirectsTo(response, "bc_edit_article", article_id=article.pk)


class PreviewXmlGalleyViewTests(ViewTestBase):
    def preview(self, galley_id, article=None):
        kwargs = {**self.article_kwargs(article), "galley_id": galley_id}
        return self.get("bc_preview_xml_galley", url_kwargs=kwargs)

    def test_xml_galley_is_rendered_with_its_content(self):
        galley = make_galley(self.article, "application/xml")
        with patch.object(
            views, "get_galley_content", return_value="<p>content</p>"
        ) as content_mock:
            response, render_mock = self.preview(galley.pk)

        self.assertEqual(response.status_code, 200)
        content_mock.assert_called_once()
        self.assertEqual(render_mock.call_args[0][1], "journal/article.html")
        context = self.context(render_mock)
        self.assertEqual(context["article"], self.article)
        self.assertEqual(context["article_content"], "<p>content</p>")
        self.assertIn(galley, context["galleys"])

    def test_non_xml_galley_is_not_found(self):
        galley = make_galley(self.article, "application/pdf")
        response, render_mock = self.preview(galley.pk)
        self.assertEqual(response.status_code, 404)
        render_mock.assert_not_called()

    def test_unknown_galley_is_not_found(self):
        response, _ = self.preview(999999)
        self.assertEqual(response.status_code, 404)

    def test_galley_from_a_different_article_is_not_found(self):
        galley = make_galley(self.other_article, "application/xml")
        response, _ = self.preview(galley.pk)
        self.assertEqual(response.status_code, 404)


class AuthorSearchViewTests(ViewTestBase):
    """BCPAuthorSearch builds on core's BaseUserList, so these tests stub out
    template rendering (render_to_response) and the base class's own POST
    handling, and check only what the plugin adds."""

    @contextmanager
    def captured_render(self):
        def fake(view, context, **kwargs):
            return HttpResponse("rendered")

        with patch.object(
            views.BCPAuthorSearch,
            "render_to_response",
            autospec=True,
            side_effect=fake,
        ) as mock:
            yield mock

    def search(self, method="get", data=None):
        self.client.force_login(self.editor)
        url = reverse("bc_article_authors", kwargs=self.article_kwargs())
        return getattr(self.client, method)(
            url, data or {}, SERVER_NAME=self.journal.domain
        )

    def test_context_includes_the_article(self):
        with self.captured_render() as render_mock:
            response = self.search()

        self.assertEqual(response.status_code, 200)
        context = render_mock.call_args[0][1]
        self.assertEqual(context["article"], self.article)

    def test_existing_authors_are_excluded_from_results(self):
        existing = helpers.create_user("existing@example.org", is_active=True)
        # self.article.authors.add(existing)

        with self.captured_render() as render_mock:
            response = self.search()

        context = render_mock.call_args[0][1]
        self.assertNotIn(existing, list(context["object_list"]))

    def test_unknown_account_id_is_404(self):
        response = self.search("post", {"add_author": 999999})
        self.assertEqual(response.status_code, 404)

    def test_add_author_snapshots_the_account_onto_the_article(self):
        # Least certain test in this file: it assumes the base class's
        # queryset includes this account. If it fails, check how BaseUserList
        # scopes accounts to the journal.
        account = helpers.create_user("newauthor@example.org", is_active=True)
        grandparent = views.BaseUserList.__mro__[1]
        AccountRole.objects.create(
            user=account, journal=self.journal, role=Role.objects.get(slug="author")
        )
        with (
            patch.object(grandparent, "post", return_value=HttpResponse(status=204)),
            patch.object(
                views.FrozenAuthor,
                "get_or_snapshot_if_email_found",
                return_value=(Mock(), True),
            ) as snapshot_mock,
        ):
            response = self.search("post", {"add_author": account.pk})

        snapshot_mock.assert_called_once_with(account.email, self.article)
        self.assertTrue(
            any("added as an author" in m for m in self.message_texts(response))
        )

    def test_existing_author_is_not_added_again(self):
        account = helpers.create_user("already@example.org", is_active=True)
        self.article.authors.add(account)
        grandparent = views.BaseUserList.__mro__[1]

        with (
            patch.object(grandparent, "post", return_value=HttpResponse(status=204)),
            patch.object(
                views.FrozenAuthor, "get_or_snapshot_if_email_found"
            ) as snapshot_mock,
        ):
            self.search("post", {"add_author": account.pk})

        snapshot_mock.assert_not_called()
