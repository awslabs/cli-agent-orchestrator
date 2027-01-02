"""Docs vocabulary and the prepared skill-rename retirement step (W10).

**Validates: Requirements 21.4, 21.5**

Two things are asserted here.

The **docs vocabulary rule** — "event plugin" and "agent plugin" are always
qualified, bare "plugin" only inside a document whose title already scopes it —
is checked mechanically, because a rule enforced by review alone decays.

The **retirement step** for renaming ``cao-plugin`` to ``cao-event-plugin``
(decision M4) is active. The tests below drive the mechanism through a synthetic
rename, and then through the real upgrade of an install that holds the old name.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from cli_agent_orchestrator.cli.commands import init as init_module

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
V2_5_4_TREE = Path(__file__).parent / "fixtures" / "cao_plugin_v2_5_4_tree.json"


class TestDocsVocabulary:
    """Requirement 21.4."""

    def test_agent_plugins_doc_exists(self):
        assert (DOCS / "agent-plugins.md").is_file()

    def test_event_plugin_doc_keeps_its_path(self):
        """Renaming the file would break inbound links for no comprehension gain."""
        assert (DOCS / "plugins.md").is_file()

    def test_event_plugin_doc_is_retitled(self):
        first_line = (DOCS / "plugins.md").read_text(encoding="utf-8").splitlines()[0]
        assert first_line.strip() == "# Event Plugins"

    def test_each_doc_banners_the_other(self):
        """A reader who lands on either page learns the other exists."""
        event_doc = (DOCS / "plugins.md").read_text(encoding="utf-8")
        agent_doc = (DOCS / "agent-plugins.md").read_text(encoding="utf-8")

        assert "agent-plugins.md" in event_doc
        assert "Agent Plugins" in event_doc.split("## ")[0]  # in the banner, before any section
        assert "plugins.md" in agent_doc
        assert "Event Plugins" in agent_doc.split("## ")[0]

    def test_the_retracted_roadmap_promise_is_recorded_not_deleted(self):
        """The `cao plugin` verb conflict is called out where it was promised."""
        event_doc = (DOCS / "plugins.md").read_text(encoding="utf-8")
        assert "M1" in event_doc


def _prose_of(doc: str) -> str:
    """``doc``'s prose, with code, links and paths removed.

    A bare ``plugin`` inside ``cao plugin add``, or inside a link to
    ``docs/plugins.md``, is not prose making a claim about the noun — it is a
    command or a filename, and neither can be "qualified" without breaking it.
    """
    text = (DOCS / doc).read_text(encoding="utf-8")
    prose = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    prose = re.sub(r"`[^`]*`", "", prose)
    return re.sub(r"\[[^\]]*\]\([^)]*\)", "", prose)


#: Matches "plugin"/"plugins" not already preceded by a qualifier.
_UNQUALIFIED_PLUGIN = re.compile(r"(?<![\w-])(?<!agent )(?<!event )plugins?\b", re.I)

#: Docs whose H1 does **not** scope the noun. Every prose occurrence must be
#: qualified. ``control-planes.md`` earns its place by listing the event plugin
#: system as an outbound control plane — exactly the context where a bare
#: "plugin" now reads ambiguously. The five docs after it are the former
#: vocabulary backlog, brought in line: every occurrence was an event-plugin
#: reference and now says so.
_UNSCOPED_DOCS = [
    # #801 ephemeral agents: one agent-plugin reference, in the honesty statement.
    "ephemeral-agents.md",
    "skills.md",
    "control-planes.md",
    "codex-cli.md",
    "knowledge-graph-viewing.md",
    "mcp-apps.md",
    "memory.md",
    "otel-deployment.md",
    # Provider docs that gained an agent-plugin MCP-delivery note in review 3 on
    # #584. Every occurrence in them is CAO's own noun, so the strict rule fits
    # directly — no third-party "Plugin" to work around.
    "omp-cli.md",
    "grok-cli.md",
    "hermes.md",
    "mock-cli-provider.md",
    # Gained an agent-plugin transport note in review 4 on #584 (item 5). Same
    # situation as the three above: CAO's own noun throughout, no vendor "Plugin".
    "kimi-cli.md",
    "qwen-cli.md",
    # Mistral Vibe guide: its one reference is agent-plugin MCP delivery, in the
    # qualified spelling. Vibe's own plugin system is not mentioned.
    "vibe-cli.md",
    # Gained an agent-plugin working-directory note in review 4 on #584 (item 4).
    # Each had ZERO plugin occurrences before, so the strict rule applies cleanly.
    "antigravity-cli.md",
    "kiro-cli.md",
    "claude-code.md",
    "copilot-cli.md",
    # Gained an agent-plugin MCP-delivery section on #465 — CAO's own noun
    # throughout, no vendor "Plugin", so the strict rule applies.
    "devin-cli.md",
    # PR #1000 (#827): "What an approval does not cover" names agent-plugin MCP
    # delivery as a launch input outside plan_id. CAO's own noun, qualified.
    "workflows.md",
    # #1062: gained one agent-plugin reference, naming `cao-ops` as the operator
    # context the ops-MCP gate leaves unchanged. It had ZERO plugin occurrences
    # before, so the strict rule applies cleanly. (tool-restrictions.md gained the
    # same reference but also carries a third party's bare noun: see
    # _THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS.)
    "decisions.md",
    # PR #652: the weekly release does not count the bot's
    # `chore(agent-plugin): repin packages to vX.Y.Z` commit, and the doc quotes that
    # subject so an operator can recognise it. CAO's own noun, inside a code span.
    "RELEASING.md",
    # Remote CAO guide: the only occurrences are AWS's own `session-manager-plugin`
    # program, inside code spans. No CAO plugin system is mentioned.
    "remote.md",
]

#: Docs whose H1 scopes the noun ("# Event Plugins", "# Agent Plugins"), so bare
#: "plugin" is legitimate *after* the reader has been oriented. They are NOT
#: exempt — see ``TestDocsVocabularyInScopedDocs``.
_SCOPED_DOCS = ["agent-plugins.md", "plugins.md"]

#: Docs where the bare noun names a **third party's own** plugin concept, which
#: Requirement 21.4's event/agent qualifiers would misdescribe. Not a backlog —
#: a permanent, justified exemption, listed rather than silently skipped.
#:
#: The point of the list is that it is a **list**: the coverage test below fails
#: for any *new* plugin-mentioning doc, so this cannot quietly grow. The former
#: backlog entries (codex-cli, knowledge-graph-viewing, mcp-apps, memory,
#: otel-deployment) were all event-plugin references and were qualified and
#: promoted into ``_UNSCOPED_DOCS``.
_VOCABULARY_BACKLOG_DOCS = [
    "cursor-cli.md",  # a Cursor plugin manifest — third-party, qualifying it would be wrong
    "opencode-cli.md",  # OpenCode's own plugin system (its Node.js prerequisite) — same reason
    "minimax-code.md",  # MiniMax's own "Plugin" schema and user-installed Plugins — same reason
    # Its one bare "plugin" is the operator's Claude Code plugins (the subagent bullet:
    # "can be any agent in the operator's Claude Code agent store or plugins"). That is
    # Claude Code's own extension system, not a CAO agent plugin, so no CAO qualifier fits.
    # Since #1062 the doc ALSO cites CAO's agent plugins (the `cao-ops` operator
    # context), so it is declared in _THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS too.
    "tool-restrictions.md",
    # Its two bare "plugin" mentions are Claude Code plugins and plugins installed in
    # Kiro Crew, both reaching the CAO Shelf relay chat's model: third-party extension
    # systems, not CAO agent or event plugins. It does not cite CAO agent plugins.
    "kiro-crew.md",
]

#: Third-party-plugin docs that **also** legitimately reference CAO's agent
#: plugins, declared explicitly rather than discovered.
#:
#: The original contract assumed the two were mutually exclusive: a doc naming a
#: third party's plugin concept was presumed never to discuss agent plugins, and
#: the moment one did it was told to "qualify its prose and move to
#: ``_UNSCOPED_DOCS``". Review 3 on #584 showed that instruction can be
#: impossible to follow. Provider docs must now document what agent-plugin MCP
#: delivery does on their provider (OpenCode's grant sidecar; MiniMax's
#: server-name constraint), while the same doc keeps describing that vendor's own
#: capital-P "Plugin" — a noun neither ``agent`` nor ``event`` can correctly
#: qualify. Promotion to ``_UNSCOPED_DOCS`` would demand exactly that misnaming.
#:
#: So membership here is a narrower promise than the backlog's, not a wider
#: exemption: the third party's own noun may stay bare, but every reference to
#: **CAO's** system must use the qualified ``agent plugin`` / ``agent-plugin``
#: spelling. The list stays the reviewer-visible signal — a doc cannot start
#: citing agent plugins without appearing here.
_THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS = [
    "minimax-code.md",
    "opencode-cli.md",
    # Review 4 on #584 (item 4) added an agent-plugin working-directory note to it.
    # Its bare noun is Cursor's own plugin manifest, which no CAO qualifier fits, so
    # it takes the narrower promise here rather than moving to _UNSCOPED_DOCS.
    "cursor-cli.md",
    # #1062 names `cao-ops` in the operator agent-plugin as the operator context the
    # ops-MCP gate leaves unchanged (qualified spelling). Its one bare noun is the
    # operator's Claude Code plugins, which no CAO qualifier fits.
    "tool-restrictions.md",
]

#: Every spelling that counts as *qualified* when naming CAO's agent plugins.
#:
#: ``agent-plugin`` (hyphenated, singular) is included because it was a real
#: loophole: the contract test looked only for ``agent plugin`` and
#: ``agent-plugins.md``, so prose like "agent-plugin servers default to their
#: PLUGIN_ROOT" referenced the system while reading as unclassified to the guard.
_AGENT_PLUGIN_MENTIONS = ("agent plugin", "agent-plugin", "agent-plugins.md")


def _cites_agent_plugins(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in _AGENT_PLUGIN_MENTIONS)


class TestDocsVocabularyInUnscopedDocs:
    """Requirement 21.4 — the strict rule, for docs whose title scopes nothing."""

    @pytest.mark.parametrize("doc", _UNSCOPED_DOCS)
    def test_every_prose_occurrence_is_qualified(self, doc):
        unqualified = [match.group(0) for match in _UNQUALIFIED_PLUGIN.finditer(_prose_of(doc))]
        assert unqualified == [], f"{doc}: unqualified 'plugin' in prose: {unqualified}"

    @pytest.mark.parametrize("doc", _UNSCOPED_DOCS)
    def test_the_doc_really_has_no_scoping_title(self, doc):
        """The strict rule must apply for the stated reason, not by accident.

        If one of these docs were retitled to something containing "Plugin", the
        strict check above would become the wrong rule for it, and this test is
        what makes that a visible failure instead of a silent mismatch between the
        list and the reason for the list.
        """
        title = (DOCS / doc).read_text(encoding="utf-8").splitlines()[0]
        assert "Plugin" not in title, f"{doc} now has a scoping title; move it to _SCOPED_DOCS"


class TestDocsVocabularyInScopedDocs:
    """Requirement 21.4 — the rule that actually applies to a scoped document.

    The previous version of this guard parametrized over all four docs and then
    early-returned for any title containing "Plugin". That exempted
    ``agent-plugins.md`` and ``plugins.md`` — the two documents where confusing the
    two plugin systems does the most damage, and the two the commit message
    claimed the guard covered. Only ``skills.md`` and ``control-planes.md`` were
    ever checked.

    A scoped doc cannot sensibly obey the strict rule: "# Event Plugins" exists
    precisely so the body can say "plugin" without repeating the qualifier in every
    sentence. The rule that *does* apply is about orientation — the noun must be
    qualified where the reader first meets it, and the other system must be named
    so a reader who arrived at the wrong page finds out.
    """

    @pytest.mark.parametrize("doc", _SCOPED_DOCS)
    def test_the_doc_has_a_scoping_title(self, doc):
        """The exemption from the strict rule is earned by the title, so assert it."""
        title = (DOCS / doc).read_text(encoding="utf-8").splitlines()[0]
        assert "Plugin" in title, f"{doc} has no scoping H1; move it to _UNSCOPED_DOCS"

    @pytest.mark.parametrize("doc", _SCOPED_DOCS)
    def test_the_noun_is_qualified_on_first_reference(self, doc):
        """The first prose mention of the noun carries its qualifier.

        Checked in the **banner region** — everything before the first ``## ``
        heading — because that is what a reader sees before deciding whether they
        are on the right page, and it is where both docs already disambiguate.
        """
        banner = _prose_of(doc).split("\n## ")[0]

        assert _UNQUALIFIED_PLUGIN.search(banner) is None or any(
            phrase in banner.lower() for phrase in ("agent plugin", "event plugin")
        ), f"{doc}: the banner uses bare 'plugin' without ever qualifying it"

    @pytest.mark.parametrize("doc", _SCOPED_DOCS)
    def test_the_banner_names_the_other_system(self, doc):
        """A reader on the wrong page must be told the other one exists.

        Overlaps ``test_each_doc_banners_the_other`` deliberately: that one asserts
        the cross-link, this one asserts the *vocabulary* — that the other system is
        named in words, not merely hyperlinked, since a link's URL is stripped from
        prose and a reader skimming headings would miss it.
        """
        banner = _prose_of(doc).split("\n## ")[0].lower()
        other = "event plugin" if doc == "agent-plugins.md" else "agent plugin"
        assert other in banner, f"{doc}: banner never names the other system ('{other}')"


class TestNoPluginDocIsSilentlyExempt:
    """The guard's coverage is itself asserted, because it silently lost half before.

    The original defect was not a wrong rule, it was an **invisible** one: a
    ``return`` inside a parametrized test meant two of four docs were never
    checked, and nothing said so. Every doc that mentions plugins is now in
    exactly one of three named lists, and adding a doc to none of them fails.
    """

    _ALL_LISTS = {
        "_UNSCOPED_DOCS": _UNSCOPED_DOCS,
        "_SCOPED_DOCS": _SCOPED_DOCS,
        "_VOCABULARY_BACKLOG_DOCS": _VOCABULARY_BACKLOG_DOCS,
    }

    def test_the_lists_do_not_overlap(self):
        """A doc in two lists would be checked under two rules, one of them wrong."""
        seen: dict = {}
        for list_name, docs in self._ALL_LISTS.items():
            for doc in docs:
                assert doc not in seen, f"{doc} is in both {seen[doc]} and {list_name}"
                seen[doc] = list_name

    def test_every_plugin_mentioning_doc_is_classified(self):
        """No doc that talks about plugins may sit outside all three lists.

        This is the test that would have caught the original defect. A new doc that
        discusses either plugin system must declare which rule it lives under,
        rather than being covered by none while looking covered.
        """
        classified = {doc for docs in self._ALL_LISTS.values() for doc in docs}

        mentions_plugins = {
            path.name
            for path in sorted(DOCS.glob("*.md"))
            if "plugin" in path.read_text(encoding="utf-8").lower()
        }

        unclassified = sorted(mentions_plugins - classified)
        assert not unclassified, (
            "doc(s) mention plugins but are in none of "
            + ", ".join(self._ALL_LISTS)
            + ": "
            + ", ".join(unclassified)
            + ". Add each to the list matching its situation, so the rule applied is explicit."
        )

    def test_every_listed_doc_exists(self):
        """A renamed or deleted doc must leave the list, or its rule silently stops."""
        missing = [
            f"{list_name}:{doc}"
            for list_name, docs in self._ALL_LISTS.items()
            for doc in docs
            if not (DOCS / doc).is_file()
        ]
        assert not missing, "listed doc(s) do not exist: " + ", ".join(missing)

    @pytest.mark.parametrize("doc", _VOCABULARY_BACKLOG_DOCS)
    def test_a_backlog_doc_that_cites_agent_plugins_declares_it(self, doc):
        """A third-party-plugin doc may cite agent plugins only if it says so here.

        A bare "plugin" in a doc that predates agent plugins is ambiguous but
        harmless as long as the doc never discusses agent plugins. The moment one
        does, its unqualified prose becomes actively misleading — so the doc has to
        declare which rule it now lives under. Two destinations, and the right one
        depends on whose noun the doc is using:

        * ``_UNSCOPED_DOCS`` when every occurrence can be qualified; or
        * ``_THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS`` when the bare noun names a
          vendor's own product, which no CAO qualifier can correctly describe.

        Either way the citation is visible in a list a reviewer reads, which is the
        property that matters. Silence is the only outcome this forbids.
        """
        text = (DOCS / doc).read_text(encoding="utf-8")
        if not _cites_agent_plugins(text):
            return  # Still purely about the other system; nothing to declare.
        assert doc in _THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS, (
            f"{doc} now references agent plugins, so bare 'plugin' in it is ambiguous. "
            f"Qualify its prose and move it to _UNSCOPED_DOCS, or — if its bare noun is "
            f"a third party's own product that no CAO qualifier fits — add it to "
            f"_THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS."
        )

    @pytest.mark.parametrize("doc", _THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS)
    def test_a_declared_doc_really_does_cite_agent_plugins(self, doc):
        """The narrower promise must still be earned, or the entry is stale.

        A doc listed here but no longer citing agent plugins belongs back in the
        plain backlog, where the stricter "does not discuss them at all" rule
        applies again.
        """
        assert doc in _VOCABULARY_BACKLOG_DOCS, f"{doc} must also be a third-party-plugin doc"
        assert _cites_agent_plugins((DOCS / doc).read_text(encoding="utf-8")), (
            f"{doc} no longer references agent plugins — remove it from "
            f"_THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS so the stricter rule applies again."
        )

    # NOTE — there is deliberately no mechanical content check for the docs in
    # `_THIRD_PARTY_DOCS_CITING_AGENT_PLUGINS`, and that is a considered decision
    # rather than an omission.
    #
    # A first attempt shipped one and independent review correctly called it
    # decorative: it tested three literal phrases, only at their first occurrence,
    # inside a 40-character window, and none of the three occurred in either doc —
    # so it matched nothing while looking like enforcement.
    #
    # The obvious repair was to lean on case: in these docs the vendor's product is
    # "Plugin" and CAO's is "plugin", so flag every lowercase bare occurrence. That
    # premise is false. `opencode-cli.md`'s prerequisites describe *OpenCode's own*
    # extension system as "its plugin system", lowercase, which is how OpenCode
    # writes it. Any regex strong enough to pass that line needs a phrase allowlist,
    # which is how the first version became decorative in the first place.
    #
    # What is enforced instead is the *declaration*: the two tests above make a doc
    # unable to start citing agent plugins without appearing in this list, where a
    # reviewer reads it. The narrower promise (CAO's noun qualified, the vendor's
    # left alone) is held by review, and the six bare CAO references this commit
    # introduced were qualified when the check was removed rather than left behind
    # it. Do not re-add a matcher without a discriminator that survives that
    # OpenCode line.


class TestCaoPluginRenameIsActive:
    """Decision M4: ``cao-plugin`` is now ``cao-event-plugin``."""

    def test_the_rename_map_holds_the_m4_pair(self):
        assert init_module.SKILL_RENAMES == {"cao-plugin": "cao-event-plugin"}

    def test_sync_skills_ships_only_the_new_name(self):
        import sys

        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import sync_skills

        assert "cao-event-plugin" in sync_skills.SHIPPED_SKILLS
        assert "cao-plugin" not in sync_skills.SHIPPED_SKILLS

    def test_the_coupling_is_documented_where_a_renamer_would_look(self):
        """A future renamer reads the allowlist; the warning has to be there."""
        source = (REPO_ROOT / "scripts" / "sync_skills.py").read_text(encoding="utf-8")
        assert "SKILL_RENAMES" in source

    def test_the_shipped_digests_are_pinned(self):
        """Every tree a release shipped as ``cao-plugin``, from
        ``scripts/skill_rename_digests.py``. A change here needs that script's
        output, not a hand edit."""
        assert init_module.SKILL_RENAME_SHIPPED_DIGESTS == {
            "cao-plugin": frozenset(
                {
                    # v2.3.0 to v2.5.4 (git tree 99f6dbd)
                    "28f1086f18e4f27759d4b0b79a7531c78b857e0f85d665533b381163da68ab42",
                    # v2.5.5 (git tree 904a55c)
                    "1e795b3964a4b6663526368f6bdfe3f2a02e9df01df4c2a3623e861608c90a81",
                }
            )
        }

    def test_every_renamed_skill_has_a_digest_entry(self):
        assert set(init_module.SKILL_RENAME_SHIPPED_DIGESTS) == set(init_module.SKILL_RENAMES)

    def test_the_v2_5_4_fixture_is_the_tagged_tree(self):
        """The fixture is the release's bytes, when the checkout has the tag."""
        import json
        import subprocess

        files = json.loads(V2_5_4_TREE.read_text(encoding="utf-8"))["files"]
        prefix = "src/cli_agent_orchestrator/skills/cao-plugin"
        try:
            listing = subprocess.run(
                ["git", "ls-tree", "-r", "--name-only", "v2.5.4", prefix],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split()
        except (OSError, subprocess.CalledProcessError):
            pytest.skip("release tag v2.5.4 is not in this checkout")
        if not listing:
            pytest.skip("release tag v2.5.4 is not in this checkout")
        assert sorted(n[len(prefix) + 1 :] for n in listing) == sorted(files)
        for name in listing:
            blob = subprocess.run(
                ["git", "show", f"v2.5.4:{name}"], cwd=REPO_ROOT, check=True, capture_output=True
            ).stdout
            assert blob.decode("utf-8") == files[name[len(prefix) + 1 :]], name

    def test_the_v2_5_4_fixture_has_the_recorded_digest(self, tmp_path):
        folder = TestUpgradeFromTheOldSkillName._install_release_copy(tmp_path)
        assert (
            init_module._skill_tree_digest(folder)
            in init_module.SKILL_RENAME_SHIPPED_DIGESTS["cao-plugin"]
        )


class TestUpgradeFromTheOldSkillName:
    """An install that holds the old ``cao-plugin`` folder ends with the new one."""

    @pytest.fixture
    def store(self, tmp_path, monkeypatch):
        path = tmp_path / "skills"
        path.mkdir()
        monkeypatch.setattr(init_module, "SKILLS_DIR", path)
        return path

    @staticmethod
    def _install_old_copy(store: Path) -> Path:
        """What a pre-rename ``cao init`` from unreleased ``main`` left behind:
        today's skill under the old name."""
        import shutil
        from importlib import resources

        with resources.as_file(
            resources.files("cli_agent_orchestrator.skills") / "cao-event-plugin"
        ) as packaged:
            old = store / "cao-plugin"
            shutil.copytree(packaged, old)
        skill_md = old / "SKILL.md"
        text = skill_md.read_text(encoding="utf-8").replace(
            "name: cao-event-plugin", "name: cao-plugin", 1
        )
        skill_md.write_text(text, encoding="utf-8")
        return old

    @staticmethod
    def _install_release_copy(store: Path) -> Path:
        """What ``cao init`` from v2.3.0 to v2.5.4 left behind: the exact bytes of
        the v2.5.4 ``cao-plugin`` tree, whose text is not today's (#1119 changed it)."""
        import json

        old = store / "cao-plugin"
        files = json.loads(V2_5_4_TREE.read_text(encoding="utf-8"))["files"]
        for rel, text in files.items():
            target = old / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        return old

    def test_old_folder_is_replaced_and_no_stale_dir_remains(self, store):
        old = self._install_old_copy(store)

        init_module.seed_default_skills()

        assert (store / "cao-event-plugin" / "SKILL.md").is_file()
        assert not old.exists()
        assert not (store / "cao-plugin").exists()

    def test_the_rename_is_idempotent(self, store):
        self._install_old_copy(store)

        init_module.seed_default_skills()
        first = sorted(p.name for p in store.iterdir())
        assert init_module.seed_default_skills() == 0
        assert sorted(p.name for p in store.iterdir()) == first
        assert "cao-plugin" not in first

    def test_a_customized_old_folder_is_kept(self, store, caplog):
        old = self._install_old_copy(store)
        (old / "notes.md").write_text("mine", encoding="utf-8")

        with caplog.at_level("WARNING"):
            init_module.seed_default_skills()

        assert (store / "cao-event-plugin").is_dir()
        assert (old / "notes.md").is_file()
        assert "may hold local edits" in caplog.text

    def test_a_release_seeded_copy_is_retired_without_a_warning(self, store, caplog):
        """Every install seeded by v2.3.0 to v2.5.4 holds this tree. It differs
        from today's skill, but its digest is a shipped one, so it is retired."""
        old = self._install_release_copy(store)
        assert init_module._trees_differ(old, self._packaged_new()), "fixture must be older text"

        with caplog.at_level("WARNING"):
            init_module.seed_default_skills()

        assert (store / "cao-event-plugin" / "SKILL.md").is_file()
        assert not old.exists()
        assert "cao-plugin" not in caplog.text

    def test_a_release_copy_is_not_retired_before_its_replacement_exists(self, store):
        """A shipped digest is not enough on its own: with no ``cao-event-plugin``
        folder, retiring ``cao-plugin`` would leave the store with neither."""
        old = self._install_release_copy(store)

        assert init_module._retire_renamed_skills() == []
        assert old.is_dir()

    def test_an_edited_release_copy_is_kept_with_a_warning(self, store, caplog):
        """The same release tree with one edited line is no longer a shipped tree."""
        old = self._install_release_copy(store)
        skill_md = old / "SKILL.md"
        skill_md.write_text(
            skill_md.read_text(encoding="utf-8") + "\nMy own note.\n", encoding="utf-8"
        )

        with caplog.at_level("WARNING"):
            init_module.seed_default_skills()

        assert (store / "cao-event-plugin" / "SKILL.md").is_file()
        assert (old / "SKILL.md").is_file()
        assert "cao-plugin" in caplog.text and "may hold local edits" in caplog.text
        assert "local modifications" not in caplog.text

    @pytest.mark.parametrize("extra", ["notes.md", ".notes"])
    def test_a_release_copy_with_an_extra_file_is_kept(self, store, caplog, extra):
        """The digest decides a deletion, so it must cover every file, dotfiles
        included: a release tree plus one file of the operator's is not shipped."""
        old = self._install_release_copy(store)
        (old / extra).write_text("mine", encoding="utf-8")

        with caplog.at_level("WARNING"):
            init_module.seed_default_skills()

        assert (old / extra).is_file()
        assert "may hold local edits" in caplog.text

    def test_a_release_copy_that_cannot_be_read_is_kept(self, store, caplog, monkeypatch):
        """An unreadable file gives no digest, and no digest is never "shipped".

        ``_trees_differ`` walks a set, so whether it reaches the unreadable file
        (and raises, which also keeps the folder) or ``SKILL.md`` first depends on
        the process's hash seed. It is pinned to "differs", which the v2.5.4 text
        does anyway, so the digest alone decides here.
        """
        import os

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root can read a mode-000 file")
        monkeypatch.setattr(init_module, "_trees_differ", lambda left, right: True)
        old = self._install_release_copy(store)
        unreadable = old / "references" / "plugin-template.md"
        unreadable.chmod(0)
        try:
            assert init_module._skill_tree_digest(old) is None
            with caplog.at_level("WARNING"):
                init_module.seed_default_skills()
            assert unreadable.exists()
            assert "may hold local edits" in caplog.text
        finally:
            unreadable.chmod(0o644)

    @staticmethod
    def _packaged_new() -> Path:
        from importlib import resources

        with resources.as_file(
            resources.files("cli_agent_orchestrator.skills") / "cao-event-plugin"
        ) as packaged:
            return Path(packaged)


class TestRetirementMechanism:
    """Drive the mechanism through a synthetic rename, so M4 is a data edit."""

    @pytest.fixture
    def skills_dir(self, tmp_path, monkeypatch):
        path = tmp_path / "skills"
        path.mkdir()
        monkeypatch.setattr(init_module, "SKILLS_DIR", path)
        return path

    def _write(self, folder: Path, name: str, body: str = "Shared body.") -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Authoring guide.\n---\n\n{body}\n",
            encoding="utf-8",
        )
        return folder

    def test_an_unmodified_old_folder_is_retired(self, skills_dir, monkeypatch):
        self._write(skills_dir / "old-name", "old-name")
        self._write(skills_dir / "new-name", "new-name")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        retired = init_module._retire_renamed_skills()

        assert retired == ["old-name"]
        assert not (skills_dir / "old-name").exists()
        assert (skills_dir / "new-name" / "SKILL.md").is_file()

    def test_a_locally_modified_old_folder_is_kept_with_a_warning(
        self, skills_dir, monkeypatch, caplog
    ):
        """Deleting an operator's edits to tidy a catalog is the worse outcome."""
        self._write(skills_dir / "old-name", "old-name", body="I customized this.")
        self._write(skills_dir / "new-name", "new-name")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        with caplog.at_level("WARNING"):
            retired = init_module._retire_renamed_skills()

        assert retired == []
        assert (skills_dir / "old-name").exists()
        assert "may hold local edits" in caplog.text

    def test_nothing_is_retired_before_the_replacement_exists(self, skills_dir, monkeypatch):
        self._write(skills_dir / "old-name", "old-name")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        assert init_module._retire_renamed_skills() == []
        assert (skills_dir / "old-name").exists()

    def test_an_extra_file_counts_as_a_modification(self, skills_dir, monkeypatch):
        self._write(skills_dir / "old-name", "old-name")
        (skills_dir / "old-name" / "notes.md").write_text("mine", encoding="utf-8")
        self._write(skills_dir / "new-name", "new-name")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        assert init_module._retire_renamed_skills() == []
        assert (skills_dir / "old-name").exists()

    def test_a_missing_file_counts_as_a_modification(self, skills_dir, monkeypatch):
        """An old copy the operator deleted a reference file from is an edit."""
        old = self._write(skills_dir / "old-name", "old-name")
        new = self._write(skills_dir / "new-name", "new-name")
        (new / "references").mkdir()
        (new / "references" / "guide.md").write_text("v1", encoding="utf-8")
        assert not (old / "references").exists()
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        assert init_module._retire_renamed_skills() == []
        assert (skills_dir / "old-name").exists()

    def test_a_body_name_line_is_content(self, skills_dir, monkeypatch):
        """Only the frontmatter ``name:`` line is ignored; one in the body, such as
        a YAML example, is content, so an edit to it keeps the folder."""
        self._write(skills_dir / "old-name", "old-name", body="```yaml\nname: my-edit\n```")
        self._write(skills_dir / "new-name", "new-name", body="```yaml\nname: example\n```")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        assert init_module._retire_renamed_skills() == []
        assert (skills_dir / "old-name").exists()

    def test_a_listed_digest_retires_a_folder_that_differs(self, skills_dir, monkeypatch):
        old = self._write(skills_dir / "old-name", "old-name", body="Release text.")
        self._write(skills_dir / "new-name", "new-name", body="Current text.")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})
        monkeypatch.setattr(
            init_module,
            "SKILL_RENAME_SHIPPED_DIGESTS",
            {"old-name": frozenset({init_module._skill_tree_digest(old)})},
        )

        assert init_module._retire_renamed_skills() == ["old-name"]

    def test_the_digest_ignores_only_the_frontmatter_name(self, tmp_path):
        a = self._write(tmp_path / "a", "a")
        b = self._write(tmp_path / "b", "b")
        c = self._write(tmp_path / "c", "c", body="Different.")
        assert init_module._skill_tree_digest(a) == init_module._skill_tree_digest(b)
        assert init_module._skill_tree_digest(a) != init_module._skill_tree_digest(c)

    def test_reference_files_are_compared_too(self, skills_dir, monkeypatch):
        old = self._write(skills_dir / "old-name", "old-name")
        new = self._write(skills_dir / "new-name", "new-name")
        (old / "references").mkdir()
        (new / "references").mkdir()
        (old / "references" / "guide.md").write_text("v1", encoding="utf-8")
        (new / "references" / "guide.md").write_text("v2", encoding="utf-8")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        assert init_module._retire_renamed_skills() == []

    def test_the_frontmatter_name_line_is_not_treated_as_a_modification(
        self, skills_dir, monkeypatch
    ):
        """A rename necessarily changes it, so comparing it would retire nothing."""
        self._write(skills_dir / "old-name", "old-name")
        self._write(skills_dir / "new-name", "new-name")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        assert init_module._retire_renamed_skills() == ["old-name"]

    def test_it_never_raises_on_an_unremovable_folder(self, skills_dir, monkeypatch):
        self._write(skills_dir / "old-name", "old-name")
        self._write(skills_dir / "new-name", "new-name")
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {"old-name": "new-name"})

        def boom(*args, **kwargs):
            raise PermissionError("read-only filesystem")

        monkeypatch.setattr(init_module.shutil, "rmtree", boom)

        assert init_module._retire_renamed_skills() == []  # logged, not raised

    def test_an_empty_map_is_a_no_op(self, skills_dir, monkeypatch):
        monkeypatch.setattr(init_module, "SKILL_RENAMES", {})
        self._write(skills_dir / "cao-plugin", "cao-plugin")

        assert init_module._retire_renamed_skills() == []
        assert (skills_dir / "cao-plugin").exists()
