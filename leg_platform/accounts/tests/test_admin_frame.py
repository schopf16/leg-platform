"""The frame of the administration (D-150): the side navigation on every page, the breadcrumb with the group, the way back
with Django's preserved filters, the notice for narrow windows, the colours, and the rule that the frame shows what
``PortalAdminSite.get_app_list`` allows and nothing more. The rights themselves are tested in the admin tests."""

import re
from html import unescape
from pathlib import Path
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import translation

from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user
from leg_platform.branding import contrast

ROOT = Path(settings.BASE_DIR) / "leg_platform"
CSS = (ROOT / "static" / "css" / "admin-portal.css").read_text(encoding="utf-8")
NOTICE = "Diese Seite ist für Desktop-Auflösung ausgelegt; mobile Ansicht nicht verfügbar."
NO_RIGHTS = "Ihr Konto hat noch keine Rechte in der Verwaltung. Bitte wenden Sie sich an einen Systemadministrator."
INDEX = reverse("admin:index")
GROUP_KEYS = ("users", "content", "data", "system")


def client_of(user):
    client = VerifiedClient()
    client.force_login(user)
    return client


def staff_with(email, *codenames):
    """A staff account with exactly these rights (no group)."""
    staff = create_active_user(email)
    staff.set_privileges(is_staff=True, is_superuser=False)
    staff.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return staff


def sidebar_of(html):
    """The side navigation as ``[(key, title, [(href, name), ...]), ...]``; None where the page has none."""
    found = re.search(r'<nav id="nav-sidebar"[^>]*>(.*?)</nav>', html, re.S)
    if found is None:
        return None
    groups = []
    for key, body in re.findall(r'<details class="admin-group app-([a-z]+)" open>(.*?)</details>', found.group(1), re.S):
        title = unescape(re.search(r'<summary class="admin-group-title">(.*?)</summary>', body, re.S).group(1))
        entries = [
            (href, unescape(name)) for href, name in re.findall(r'<li><a href="([^"]+)"[^>]*>(.*?)</a></li>', body, re.S)
        ]
        groups.append((key, title, entries))
    return groups


def allowed_by_the_site(user):
    """What ``get_app_list`` shows to this account, in the form of ``sidebar_of``."""
    request = RequestFactory().get(INDEX)
    request.user = user
    with translation.override("de-ch"):
        return [
            (
                group["app_label"],
                str(group["name"]),
                [(model["admin_url"], str(model["name"])) for model in group["models"]],
            )
            for group in admin.site.get_app_list(request)
        ]


def start_cards_of(html):
    """The entries of the group cards of the start page: ``{key: [href, ...]}``."""
    cards = {}
    for key, body in re.findall(r'<section class="group-card" id="group-([a-z]+)"[^>]*>(.*?)</section>', html, re.S):
        cards[key] = re.findall(r'<li><a href="([^"]+)">', body)
    return cards


class FrameTemplateTests(SimpleTestCase):
    def test_the_frame_keeps_the_blocks_of_djangos_base_template(self):
        # The frame is Django's ``admin/base.html`` with the same blocks; a Django upgrade that adds or removes a block has
        # to be looked at (D-150).
        from django.contrib.admin import __file__ as admin_init

        pattern = r"\{% block ([\w-]+)"
        django_blocks = set(
            re.findall(pattern, (Path(admin_init).parent / "templates" / "admin" / "base.html").read_text(encoding="utf-8"))
        )
        own_blocks = set(re.findall(pattern, (ROOT / "templates" / "admin" / "base.html").read_text(encoding="utf-8")))
        self.assertEqual(own_blocks - django_blocks, {"desktop-notice"})
        self.assertEqual(django_blocks - own_blocks, set())

    def test_no_admin_template_has_inline_code_or_an_external_resource(self):
        # The CSP allows the own origin only: no inline script or style, no event handler, no external address.
        templates = [*ROOT.glob("templates/admin/**/*.html"), *ROOT.glob("*/templates/admin/**/*.html")]
        self.assertGreater(len(templates), 30)
        for path in templates:
            text = path.read_text(encoding="utf-8")
            with self.subTest(template=path.relative_to(ROOT).as_posix()):
                self.assertNotRegex(text, r"<style\b|\sstyle\s*=|\son[a-z]+\s*=|javascript:")
                for tag_text in re.findall(r"<script\b[^>]*>", text):
                    self.assertIn("src=", tag_text)
                self.assertNotRegex(text, r"""<(?:link|script|img|iframe|source)\b[^>]*(?:href|src)=["']https?://""")

    def test_the_new_texts_are_translated_in_every_language_and_have_no_sharp_s(self):
        texts = (
            "This page is designed for desktop resolution; the mobile view is not available.",
            "Go to the navigation (below the page content)",
            "Hidden tasks",
            "Access and rights",
        )
        for language in ("de-ch", "fr", "it"):
            with translation.override(language):
                for text in texts:
                    with self.subTest(language=language, text=text):
                        translated = translation.gettext(text)
                        self.assertNotEqual(translated, text)
                        self.assertNotIn("ß", translated)
                back = translation.gettext("Back to %(name)s") % {"name": "X"}
                self.assertNotEqual(back, "Back to X")
                self.assertNotIn("ß", back)
        with translation.override("de-ch"):
            self.assertEqual(translation.gettext(texts[0]), NOTICE)

    def test_the_notice_is_shown_below_900_px_and_nothing_is_hidden(self):
        self.assertRegex(CSS, r"\.desktop-notice \{\s*display: none;")
        narrow = CSS[CSS.index("@media (max-width: 899px)") :]
        narrow = narrow[: narrow.index("\n}\n") + 3]
        self.assertRegex(narrow, r"\.desktop-notice \{\s*display: block;")
        # The navigation follows the content; the header stays; no rule of the notice area hides content.
        self.assertIn("order: 2;", narrow)
        self.assertNotRegex(narrow, r"display:\s*none|visibility:\s*hidden|clip")
        self.assertNotIn("pointer: coarse", CSS)

    def test_the_colours_of_the_frame_reach_the_contrast_of_the_design_rules(self):
        # 4.5:1 for text, 3:1 for lines, focus rings and the edge of a control (WCAG 2.2); both colour modes.
        def tokens(selector):
            block = re.search(re.escape(selector) + r" \{(.*?)\}", CSS, re.S).group(1)
            return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6});", block))

        light = tokens('html[data-theme="light"]')
        dark = {**light, **tokens(':root[data-theme="dark"]')}  # what the dark mode does not set stays as in the light mode
        light_page, dark_page = "#ffffff", "#121212"  # --body-bg of Django's light and dark mode
        light_panel, dark_panel = "#f8f8f8", "#212121"  # --darkened-bg
        for mode, own, page, panel in (("light", light, light_page, light_panel), ("dark", dark, dark_page, dark_panel)):
            with self.subTest(mode=mode):
                nav_background = own["portal-nav-bg"]
                self.assertGreaterEqual(contrast(own["portal-nav-fg"], nav_background), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-muted"], nav_background), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-fg"], own["portal-nav-hover"]), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-current-fg"], own["portal-nav-current-bg"]), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-current-bar"], nav_background), 3)
                self.assertGreaterEqual(contrast(own["portal-nav-focus"], nav_background), 3)
                self.assertGreaterEqual(contrast(own["portal-focus"], page), 3)
                self.assertGreaterEqual(contrast(own["portal-focus"], panel), 3)
                self.assertGreaterEqual(contrast(own["link-fg"], page), 4.5)
                self.assertGreaterEqual(contrast(own["link-fg"], panel), 4.5)
                self.assertGreaterEqual(contrast(own["portal-control-border"], page), 3)
                for button in ("button-bg", "button-hover-bg", "default-button-bg", "default-button-hover-bg"):
                    self.assertGreaterEqual(contrast("#ffffff", own[button]), 4.5, button)
                self.assertGreaterEqual(contrast(own["button-bg"], page), 3 if mode == "dark" else 1)
        # The hover colour of a link and the heading band of the group card use Django's variables of the same mode.
        self.assertGreaterEqual(contrast(light["link-hover-color"], light_page), 4.5)
        self.assertGreaterEqual(contrast("#ffffff", light["primary"]), 4.5)


@tag("mariadb")
class FrameOnEveryPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.administrator = create_active_user("frame.admin@example.org")
        cls.administrator.set_privileges(is_staff=True, is_superuser=True)
        cls.member = create_active_user("frame.member@example.org")
        cls.group = Group.objects.create(name="Frame test group")

    def urls(self):
        return (
            INDEX,
            reverse("admin:accounts_user_changelist"),
            reverse("admin:accounts_user_change", args=(self.member.pk,)),
            reverse("admin:accounts_user_history", args=(self.member.pk,)),
            reverse("admin:accounts_user_lifecycle", args=(self.member.pk, "block")),
            reverse("admin:accounts_user_reset_second_factor", args=(self.member.pk,)),
            reverse("admin:auth_group_changelist"),
            reverse("admin:auth_group_add"),
            reverse("admin:auth_group_change", args=(self.group.pk,)),
            reverse("admin:auth_group_delete", args=(self.group.pk,)),
            reverse("admin:accounts_emailtext_changelist"),
            reverse("admin:accounts_portalsettings_change", args=(1,)),
            reverse("admin:accounts_securityevent_changelist"),
            reverse("admin:community_location_changelist"),
            reverse("admin:community_gridoperator_changelist"),
            reverse("admin:datahub_datahubconfiguration_change", args=(1,)),
            reverse("admin:logs"),
            reverse("admin:logmenu"),
            reverse("admin:failed_logins"),
            reverse("admin:security_updates"),
        )

    def test_every_page_has_the_frame_the_notice_the_navigation_and_the_ways_out(self):
        client = client_of(self.administrator)
        for url in self.urls():
            with self.subTest(url=url):
                response = client.get(url, follow=True)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertIn('<a href="#content-start" class="skip-to-content-link">', html)
                self.assertEqual(html.count('<nav id="nav-sidebar"'), 1)
                self.assertEqual(html.count('class="desktop-notice" role="note"'), 1)
                self.assertIn(NOTICE, html)
                self.assertEqual(html.count("<h1"), 1)
                self.assertIn('<ol class="breadcrumbs">', html)
                self.assertIn('<span class="admin-workspace">Mitarbeitenden-Bereich</span>', html)
                self.assertEqual(html.count('class="theme-toggle"'), 1)
                # Log out is a POST with the token of the request; the ways into the portal and the password page stay.
                self.assertRegex(html, r'<form id="logout-form" method="post" action="/admin/logout/">\s*<input type="hidden" name="csrfmiddlewaretoken"')
                for target in ("/management/", "/", reverse("admin:password_change")):
                    self.assertIn(f'<a href="{target}">', html)
                # The own stylesheet is the last one of the head, so that it wins over Django's at equal weight.
                head = html[: html.index("</head>")]
                for sheet in ("base.css", "dark_mode.css", "dashboard.css", "changelists.css", "forms.css", "widgets.css"):
                    if f"/{sheet}" in head:
                        self.assertGreater(head.rindex("admin-portal.css"), head.rindex(f"/{sheet}"), sheet)
                self.assertNotRegex(html, r"<style\b|\sstyle\s*=|\son[a-z]+\s*=|javascript:")
                for script in re.findall(r"<script\b[^>]*>", html):
                    self.assertIn("src=", script)
                self.assertNotRegex(html, r"""<(?:link|script|img|iframe|source)\b[^>]*(?:href|src)=["']https?://""")
                self.assertNotIn("ß", html)

    def test_the_navigation_of_a_page_marks_exactly_the_page_that_is_shown(self):
        client = client_of(self.administrator)
        for url, name in (
            (reverse("admin:accounts_user_changelist"), "Konten"),
            (reverse("admin:accounts_user_change", args=(self.member.pk,)), "Konten"),
            (reverse("admin:logmenu"), "Protokolle"),
            (reverse("admin:logs"), "Protokolldateien"),
        ):
            with self.subTest(url=url):
                sidebar = re.search(r'<nav id="nav-sidebar".*?</nav>', client.get(url).content.decode(), re.S).group(0)
                marked = re.findall(r'<a href="[^"]+" aria-current="page">([^<]+)</a>', sidebar)
                self.assertEqual(marked, [name])

    def test_the_start_page_shows_first_steps_and_the_four_groups_as_cards_that_equal_the_navigation(self):
        html = client_of(self.administrator).get(INDEX).content.decode()
        self.assertIn('id="first-steps-title"', html)
        cards = start_cards_of(html)
        self.assertEqual(tuple(cards), GROUP_KEYS)
        navigation = {key: [href for href, _name in entries] for key, _title, entries in sidebar_of(html)}
        self.assertEqual(cards, navigation)
        for key in GROUP_KEYS:
            self.assertEqual(html.count(f'id="group-{key}"'), 1)
        # One label per group in the navigation (the summary), one heading per card; no counters, no search, no hints per entry.
        self.assertEqual(html.count('class="admin-group-title"'), 4)
        self.assertNotRegex(html, r'type="search"|id="nav-filter"|role="search"')

    def test_the_breadcrumb_has_the_group_as_a_link_to_its_card_and_the_page_last(self):
        client = client_of(self.administrator)
        for url, group, last in (
            (reverse("admin:accounts_user_changelist"), "users", "Konten"),
            (reverse("admin:accounts_emailtext_changelist"), "content", "Mailtexte"),
            (reverse("admin:community_location_changelist"), "data", "Standorte"),
            (reverse("admin:logmenu"), "system", "Protokolle"),
            (reverse("admin:failed_logins"), "system", "Fehlgeschlagene Anmeldungen"),
            (reverse("admin:security_updates"), "system", "Sicherheitsupdates"),
        ):
            with self.subTest(url=url):
                html = client.get(url).content.decode()
                crumbs = re.search(r'<ol class="breadcrumbs">(.*?)</ol>', html, re.S).group(1)
                self.assertIn(f'<li><a href="{INDEX}#group-{group}">', crumbs)
                self.assertTrue(crumbs.strip().endswith(f'<li aria-current="page">{last}</li>'), crumbs)
                self.assertIn(f'id="group-{group}"', client.get(INDEX).content.decode())

    def test_the_way_back_to_the_list_keeps_the_filters_of_the_list_and_never_leaves_the_site(self):
        client = client_of(self.administrator)
        change = reverse("admin:accounts_user_change", args=(self.member.pk,))
        listing = reverse("admin:accounts_user_changelist")

        def ways_back(html):
            return re.findall(r'<p class="back-link"><a href="([^"]+)"', html) + re.findall(
                r'<li><a href="([^"]+)">Konten</a></li>', html
            )

        for filters, wanted in (
            ("q=frame&status=active", f"{listing}?q=frame&amp;status=active"),
            ("", listing),
        ):
            with self.subTest(filters=filters):
                query = f"?_changelist_filters={quote(filters)}" if filters else ""
                html = client.get(change + query).content.decode()
                self.assertEqual(ways_back(html), [wanted, wanted])  # the link "Back to ..." and the breadcrumb
                self.assertIn("Zurück zu Konten", html)
        # A hostile value is only a query string on the list: every way back is a path of this site, the list itself.
        for hostile in ("//evil.example/", "https://evil.example/", "next=//evil.example/", "javascript:alert(1)"):
            with self.subTest(hostile=hostile):
                links = ways_back(client.get(change + f"?_changelist_filters={quote(hostile)}").content.decode())
                self.assertEqual(len(links), 2)
                for link in links:
                    parts = urlsplit(unescape(link))
                    self.assertEqual((parts.scheme, parts.netloc, parts.path), ("", "", listing))
        # The history page keeps the way back, too.
        history = reverse("admin:accounts_user_history", args=(self.member.pk,)) + f"?_changelist_filters={quote('q=frame')}"
        self.assertContains(client.get(history), f'<li><a href="{listing}?q=frame">Konten</a></li>')

    def test_a_page_that_is_the_whole_model_has_no_way_back_to_a_list_and_no_double_crumb(self):
        html = client_of(self.administrator).get(reverse("admin:accounts_portalsettings_change", args=(1,))).content.decode()
        self.assertNotIn('class="back-link"', html)
        crumbs = re.search(r'<ol class="breadcrumbs">(.*?)</ol>', html, re.S).group(1)
        self.assertEqual(crumbs.count("<li"), 3)

    def test_the_account_form_has_titled_groups_and_labelled_checkboxes(self):
        html = client_of(self.administrator).get(reverse("admin:accounts_user_change", args=(self.member.pk,))).content.decode()
        titles = re.findall(r'<h2 id="fieldset-0-\d+-heading" class="fieldset-heading">([^<]+)</h2>', html)
        self.assertEqual(titles, ["Konto", "Name", "Adresse", "Telefon", "Ausgeblendete Aufgaben", "Zugang und Rechte"])
        # The check boxes have a label that is tied to them: the accessible name is the name of the right.
        for field, name in (("is_staff", "Zugang zur Verwaltung"), ("is_superuser", "Systemadministrator")):
            self.assertRegex(html, rf'<input type="checkbox" name="{field}"[^>]*id="id_{field}"')
            self.assertRegex(html, rf'<label[^>]*\bfor="id_{field}"[^>]*>{name}</label>')
        self.assertRegex(html, r"<div class=\"readonly\">\d{3} \d{3}</div>")  # the customer number as before

    def test_a_popup_has_no_frame(self):
        response = client_of(self.administrator).get(reverse("admin:accounts_user_changelist") + "?_popup=1&_to_field=id")
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="nav-sidebar"', html)
        self.assertNotIn("desktop-notice", html)
        self.assertNotIn('id="header"', html)


@tag("mariadb")
class NavigationPerRoleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.administrator = create_active_user("role.admin@example.org")
        cls.administrator.set_privileges(is_staff=True, is_superuser=True)
        cls.nothing = staff_with("role.none@example.org")
        cls.some = staff_with("role.some@example.org", "view_user", "view_emailtext")
        cls.customer = create_active_user("role.customer@example.org")

    def sidebar(self, user, url=INDEX):
        return sidebar_of(client_of(user).get(url).content.decode())

    def test_the_navigation_of_every_role_is_what_get_app_list_allows(self):
        for user in (self.administrator, self.some):
            for url in (INDEX, reverse("admin:accounts_user_changelist")):
                with self.subTest(user=user.pk, url=url):
                    self.assertEqual(self.sidebar(user, url), allowed_by_the_site(user))

    def test_a_system_administrator_sees_the_four_groups_and_every_system_page(self):
        sidebar = self.sidebar(self.administrator)
        self.assertEqual([key for key, _title, _entries in sidebar], list(GROUP_KEYS))
        self.assertEqual([title for _key, title, _entries in sidebar], ["Benutzer", "Inhalte", "Verwaltungsdaten", "System"])
        hrefs = [href for _key, _title, entries in sidebar for href, _name in entries]
        for name in ("logs", "logmenu", "failed_logins", "security_updates"):
            self.assertIn(reverse(f"admin:{name}"), hrefs)

    def test_a_staff_account_with_some_rights_sees_those_entries_and_nothing_else(self):
        sidebar = self.sidebar(self.some)
        self.assertEqual(
            sidebar,
            [
                ("users", "Benutzer", [(reverse("admin:accounts_user_changelist"), "Konten")]),
                ("content", "Inhalte", [(reverse("admin:accounts_emailtext_changelist"), "Mailtexte")]),
            ],
        )
        html = client_of(self.some).get(INDEX).content.decode()
        self.assertEqual(start_cards_of(html), {"users": [reverse("admin:accounts_user_changelist")], "content": [reverse("admin:accounts_emailtext_changelist")]})
        for page in ("logs", "logmenu", "failed_logins", "security_updates"):
            self.assertNotIn(reverse(f"admin:{page}"), html)
        self.assertNotIn("/admin/community/", html)
        self.assertNotIn("/admin/addresses/", html)

    def test_the_pages_that_the_navigation_does_not_offer_stay_closed_to_that_role(self):
        client = client_of(self.some)
        for name in ("logs", "logmenu", "failed_logins", "security_updates"):
            with self.subTest(page=name):
                self.assertNotEqual(client.get(reverse(f"admin:{name}")).status_code, 200)
        self.assertNotEqual(client.get(reverse("admin:accounts_portalsettings_change", args=(1,))).status_code, 200)

    def test_a_staff_account_without_rights_gets_the_frame_without_a_navigation_and_one_message(self):
        response = client_of(self.nothing).get(INDEX)
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(sidebar_of(html))
        self.assertNotIn('<nav id="nav-sidebar"', html)
        self.assertEqual(html.count(NO_RIGHTS), 1)
        self.assertNotIn('href="#nav-sidebar"', html)  # no link to a navigation that is not there
        self.assertIn(NOTICE, html)
        self.assertEqual(allowed_by_the_site(self.nothing), [])

    def test_a_visitor_and_a_customer_get_no_page_of_the_administration(self):
        for client in (Client(), client_of(self.customer)):
            response = client.get(INDEX)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login/", response["Location"])
            followed = client.get(INDEX, follow=True).content.decode()
            self.assertNotIn("nav-sidebar", followed)
            self.assertNotIn("desktop-notice", followed)

    def test_the_notice_comes_in_every_language_of_the_portal(self):
        client = client_of(self.administrator)
        for code, text in (
            ("de-ch", NOTICE),
            ("fr", "Cette page est conçue pour une résolution de bureau ; la vue mobile n’est pas disponible."),
            ("it", "Questa pagina è progettata per la risoluzione desktop; la vista mobile non è disponibile."),
        ):
            with self.subTest(language=code):
                client.cookies[settings.LANGUAGE_COOKIE_NAME] = code
                self.assertIn(text, client.get(reverse("admin:accounts_user_changelist")).content.decode())
