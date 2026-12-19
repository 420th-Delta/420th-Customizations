"""Lint addon metadata and config files."""

import argparse
import ast
import logging
import re
import tomllib
from abc import ABC, abstractmethod
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Self, override

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

REPO_ROOT = Path(__file__).parent.parent
with suppress(ValueError):
    REPO_ROOT = REPO_ROOT.relative_to(Path().absolute())

log = logging.getLogger(__name__)


def main() -> str | None:
    """Run the linters and report findings.

    :returns: Summary message if any findings were reported, otherwise ``None``.
    """
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Automatically fix lints if possible",
    )

    args = parser.parse_args()
    fix: bool = args.fix

    logging.basicConfig(format="{message}", style="{", level=logging.INFO)

    def ctx_factory() -> Context:
        return Context.load(REPO_ROOT, ignore_invalid_addons=True)

    results = _run_lints(ctx_factory, fix=fix)
    for rule, findings in results.rule_findings:
        for finding in findings:
            log.warning("%5s %s", rule.id, finding)

    if results.fixed:
        return f"Found {results.total} errors ({results.fixed} fixed)."
    if results.fixable:
        return f"Found {results.total} errors ({results.fixable} fixable with --fix)."
    if results.total:
        return f"Found {results.total} errors."
    return None


@dataclass(frozen=True, kw_only=True)
class Project:
    """Project metadata loaded from ``.hemtt/project.toml``."""

    prefix: str
    mainprefix: str

    @classmethod
    def load(cls, path: Path) -> Self:
        """Load project metadata from a TOML file.

        :param path: Path to ``project.toml``.
        :returns: The loaded project metadata.
        """
        with path.open("rb") as f:
            data = tomllib.load(f)

        return cls(prefix=data["prefix"], mainprefix=data["mainprefix"])


@dataclass(frozen=True, kw_only=True)
class Addon:
    """Addon directory and its metadata files."""

    path: Path

    @property
    def name(self) -> str:
        """Return the addon directory name."""
        return self.path.name

    @property
    def pboprefix_path(self) -> Path:
        """Return the path to the addon's ``$PBOPREFIX$`` file."""
        return self.path / "$PBOPREFIX$"

    @property
    def config_path(self) -> Path:
        """Return the path to the addon's ``config.cpp`` file."""
        return self.path / "config.cpp"

    @cached_property
    def pboprefix(self) -> str:
        """Return the contents of the addon's ``$PBOPREFIX$`` file."""
        return self.pboprefix_path.read_text("utf-8")

    @cached_property
    def config(self) -> str:
        """Return the cached contents of the addon's ``config.cpp`` file."""
        return self.read_fresh_config()

    def read_fresh_config(self) -> str:
        """Read the addon's ``config.cpp`` file from disk.

        :returns: The current contents of ``config.cpp``.
        """
        return self.config_path.read_text("utf-8")

    @classmethod
    def load(cls, path: Path) -> Self:
        """Load an addon and verify its required files exist.

        :param path: Path to the addon directory.
        :returns: The loaded addon.
        :raises FileNotFoundError: If a mandatory file is missing.
        """
        addon = cls(path=path)
        # Side effects: read mandatory files to ensure they exist
        _ = addon.pboprefix
        _ = addon.config
        return addon


@dataclass(frozen=True, kw_only=True)
class Context:
    """Linting context containing project metadata and addons."""

    project: Project
    addons: tuple[Addon, ...]

    @classmethod
    def load(cls, root: Path, *, ignore_invalid_addons: bool) -> Self:
        """Load the project and addons from a repository root.

        :param root: Repository root directory.
        :param ignore_invalid_addons: Whether to skip addons with missing files.
        :returns: The loaded linting context.
        :raises FileNotFoundError: If an invalid addon is found and not ignored.
        """
        project = Project.load(root / ".hemtt" / "project.toml")

        addons: list[Addon] = []
        for path in (root / "addons").iterdir():
            try:
                addons.append(Addon.load(path))
            except FileNotFoundError as e:
                if not ignore_invalid_addons:
                    raise
                log.warning("Invalid addon: %s", e.filename)

        return cls(project=project, addons=tuple(addons))


@dataclass(frozen=True, kw_only=True)
class Finding:
    """Single lint finding at a file or line."""

    path: Path
    lineno: int | None
    message: str

    def __str__(self) -> str:
        path = str(self.path) if self.lineno is None else f"{self.path}:{self.lineno}"
        return f"{path:50} {self.message}"


class Rule(ABC):
    """Base class for lint rules."""

    @property
    @abstractmethod
    def id(self) -> str:
        """Return the rule identifier."""
        raise NotImplementedError

    @abstractmethod
    def can_fix(self) -> bool:
        """Return whether the rule can automatically fix its findings.

        :returns: ``True`` if the rule supports fixing, otherwise ``False``.
        """
        raise NotImplementedError

    @abstractmethod
    def fix(self) -> None:
        """Apply the rule's fix to the linted files."""
        raise NotImplementedError

    @abstractmethod
    def lint(self) -> Iterator[Finding]:
        """Yield findings for the linted target.

        :returns: An iterator over lint findings.
        """
        raise NotImplementedError


@dataclass(kw_only=True)
class AddonRule(Rule, ABC):
    """Base class for rules that operate on a single addon."""

    ctx: Context
    addon: Addon


@dataclass(kw_only=True)
class ProjectRule(Rule, ABC):
    """Base class for rules that operate on the whole project."""

    ctx: Context


class FixNotIdentifiedError(RuntimeError):
    """Raised when a fix is attempted before a lint identifies one."""

    def __init__(self) -> None:
        """Initialize with a fixed message."""
        super().__init__("Fix not identified by lint")


class PatchNameReplacementError(ValueError):
    """Raised when replacing a CfgPatches patch name fails."""

    def __init__(self) -> None:
        """Initialize with a fixed message."""
        super().__init__("Failed to replace CfgPatches patch name")


class PboPrefixRule(AddonRule):
    """Check that ``$PBOPREFIX$`` matches the expected addon prefix."""

    @property
    @override
    def id(self) -> str:
        return "F001"

    @override
    def can_fix(self) -> bool:
        return True

    @override
    def fix(self) -> None:
        self.addon.pboprefix_path.write_text(self._expected_pboprefix() + "\n", "utf-8")

    @override
    def lint(self) -> Iterator[Finding]:
        project = self.ctx.project
        addon = self.addon

        expected = f"{project.mainprefix}\\{project.prefix}\\addons\\{addon.name}"
        if addon.pboprefix == expected + "\n":
            return
        elif addon.pboprefix.strip() == expected:
            message = f"Expected '{expected}', got extra or missing whitespace"
            yield Finding(path=addon.pboprefix_path, lineno=1, message=message)
        else:
            message = f"Expected '{expected}', got '{addon.pboprefix.strip()}'"
            yield Finding(path=addon.pboprefix_path, lineno=1, message=message)

    def _expected_pboprefix(self) -> str:
        project = self.ctx.project
        addon = self.addon
        return f"{project.mainprefix}\\{project.prefix}\\addons\\{addon.name}"


@dataclass(kw_only=True)
class CfgPatchesNameRule(AddonRule):
    """Check that the CfgPatches class name matches the addon prefix and name."""

    _can_fix: bool = field(default=False, init=False, repr=False)
    _pattern: ClassVar[re.Pattern] = re.compile(
        r"^class\s+CfgPatches\s*{(?:\n *class\s+(\S+))?",
        re.MULTILINE | re.IGNORECASE,
    )

    @property
    @override
    def id(self) -> str:
        return "F002"

    @override
    def can_fix(self) -> bool:
        return self._can_fix

    @override
    def fix(self) -> None:
        if self._can_fix:
            self._replace_patch()
        else:
            raise FixNotIdentifiedError

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon
        m = self._pattern.search(addon.config)
        if m is None:
            message = "Expected CfgPatches class (maybe mis-formatted?)"
            yield Finding(path=addon.config_path, lineno=None, message=message)
            return

        root_lineno = _lineno_from_content_match(addon.config, m)
        patch_lineno = root_lineno + 1
        if m[1] is None:
            message = "Expected patch class after CfgPatches"
            yield Finding(path=addon.config_path, lineno=patch_lineno, message=message)
            return

        patch_name = m[1]
        expected = self._expected_patch_name()
        if patch_name != expected:
            message = f"Expected {expected}, got {patch_name}"
            self._can_fix = True
            yield Finding(path=addon.config_path, lineno=patch_lineno, message=message)

    def _expected_patch_name(self) -> str:
        return f"{self.ctx.project.prefix}_{self.addon.name}"

    def _replace_patch(self) -> None:
        config = self.addon.read_fresh_config()
        expected = self._expected_patch_name()
        repl = f"class CfgPatches {{\n    class {expected}"
        content, n = self._pattern.subn(repl, config, 1)
        if n < 1:
            raise PatchNameReplacementError
        self.addon.config_path.write_text(content, "utf-8")


def _lineno_from_content_match(content: str, m: re.Match) -> int:
    return content.count("\n", 0, m.start()) + 1


@dataclass(kw_only=True)
class DecadeLoadorderRule(AddonRule):
    """Check that ``requiredAddons[]`` includes the decade loadorder addon."""

    _can_fix: bool = field(default=False, init=False, repr=False)

    @property
    @override
    def id(self) -> str:
        return "F003"

    @override
    def can_fix(self) -> bool:
        return self._can_fix

    @override
    def fix(self) -> None:
        if self._can_fix:
            self._add_decade_patch()
        else:
            raise FixNotIdentifiedError

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon

        try:
            required, lineno = _parse_required_addons(addon.config)
        except KeyError as e:
            yield Finding(path=addon.config_path, lineno=None, message=f"Expected {e}")
            return

        decade = "A3_Data_F_Decade_Loadorder"
        if decade not in required:
            message = f"Expected '{decade}' in requiredAddons[]"
            self._can_fix = True
            yield Finding(path=addon.config_path, lineno=lineno, message=message)

    def _add_decade_patch(self) -> None:
        # Super easy to break this with requiredAddons[] = { };
        config = self.addon.read_fresh_config()
        m = REQUIRED_ADDONS_PATTERN.search(config)
        assert m is not None
        i = config.index("\n", m.start(1))
        config = config[:i] + '\n            "A3_Data_F_Decade_Loadorder",' + config[i:]
        self.addon.config_path.write_text(config, "utf-8")


REQUIRED_ADDONS_PATTERN = re.compile(
    r"^\s*requiredAddons\[\]\s*=\s*(\{[^}]+\})",
    re.MULTILINE | re.IGNORECASE,
)


def _parse_required_addons(config: str) -> tuple[Collection[str], int]:
    m = REQUIRED_ADDONS_PATTERN.search(config)
    if m is None:
        raise KeyError("requiredAddons[]")

    # Close enough
    lineno = config.count("\n", 0, m.start()) + 1
    required = re.sub(r"\s*//.+?\n", "", m[1])
    required = required.replace("{", "[").replace("}", "]")
    required = ast.literal_eval(required)

    return required, lineno


class SkipWhenMissingRule(AddonRule):
    """Check that ``skipWhenMissingDependencies`` matches external dependencies."""

    @property
    @override
    def id(self) -> str:
        return "F004"

    @override
    def can_fix(self) -> bool:
        return False

    @override
    def fix(self) -> None:
        raise NotImplementedError

    @override
    def lint(self) -> Iterator[Finding]:
        project = self.ctx.project
        addon = self.addon

        try:
            required, _ = _parse_required_addons(addon.config)
        except KeyError as e:
            yield Finding(path=addon.config_path, lineno=None, message=f"Expected {e}")
            return

        internal_prefixes = ("a3_", f"{project.prefix}_")
        external_addons = [
            req for req in required if not any(req.lower().startswith(p) for p in internal_prefixes)
        ]

        expected = int(len(external_addons) > 0)
        m = re.search(
            r"^\s*skipWhenMissingDependencies = (\d)",
            addon.config,
            re.MULTILINE | re.IGNORECASE,
        )
        if m is None:
            message = f"Expected 'skipWhenMissingDependencies = {expected}', declaration not found"
            yield Finding(path=addon.config_path, lineno=None, message=message)
            return

        lineno = _lineno_from_content_match(addon.config, m)
        value = ast.literal_eval(m[1])
        if value != expected:
            message = (
                f"Expected 'skipWhenMissingDependencies = {expected}', got '{value}' "
                f"(external addons: {', '.join(external_addons)})"
            )
            yield Finding(path=addon.config_path, lineno=lineno, message=message)


class MagazineWellPrefixRule(AddonRule):
    """Check that magazine well names use the expected addon prefix."""

    @property
    @override
    def id(self) -> str:
        return "F005"

    @override
    def can_fix(self) -> bool:
        return False

    @override
    def fix(self) -> None:
        raise NotImplementedError

    @override
    def lint(self) -> Iterator[Finding]:
        project = self.ctx.project
        addon = self.addon

        magwells_root = re.search(
            r"^class\s+CfgMagazineWells\s*\{(.+?)^\}",
            addon.config,
            re.DOTALL | re.MULTILINE | re.IGNORECASE,
        )
        if magwells_root is None:
            return  # class is optional

        magwells_root_body = addon.config[magwells_root.start(1) : magwells_root.end(1)]
        expected = f"{project.prefix}_{addon.name}_"
        exceptions = ("BI_akmags", "BI_links")
        for m in re.finditer(r"(\w+)\[\]\s*=\s*\{", magwells_root_body):
            if m[1].startswith(expected) or m[1] in exceptions:
                continue

            lineno = addon.config.count("\n", 0, magwells_root.start(1) + m.start()) + 1
            message = f"Expected '{expected}' prefix, got {m[1]}"
            yield Finding(path=addon.config_path, lineno=lineno, message=message)


class RequiredVersionRule(ProjectRule):
    """Check that all addons declare a consistent requiredVersion."""

    @property
    @override
    def id(self) -> str:
        return "F006"

    @override
    def can_fix(self) -> bool:
        return False

    @override
    def fix(self) -> None:
        raise NotImplementedError

    @override
    def lint(self) -> Iterator[Finding]:
        version_lines: list[tuple[Addon, str, int]] = []
        for addon in self.ctx.addons:
            version, lineno = self._extract_required_version(addon)
            if version is None:
                message = "Expected requiredVersion, declaration not found"
                yield Finding(path=addon.config_path, lineno=None, message=message)
                continue

            assert version is not None
            assert lineno is not None
            version_lines.append((addon, version, lineno))

        if not version_lines:
            return

        version_counts = Counter(version for _, version, _ in version_lines)
        expected = version_counts.most_common(1)[0][0]

        mismatched_versions = (v for v in version_lines if v[1] != expected)
        for addon, version, lineno in mismatched_versions:
            message = f"Expected requiredVersion = {expected}, got '{version}'"
            yield Finding(path=addon.config_path, lineno=lineno, message=message)

    @staticmethod
    def _extract_required_version(addon: Addon) -> tuple[str, int] | tuple[None, None]:
        m = re.search(
            r"^\s*requiredVersion = ([\d.]+);",
            addon.config,
            re.MULTILINE | re.IGNORECASE,
        )
        if m is None:
            return None, None

        lineno = _lineno_from_content_match(addon.config, m)
        return m[1], lineno


class NoTabsRule(AddonRule):
    """Check that config files do not contain tab characters."""

    @property
    @override
    def id(self) -> str:
        return "S001"

    @override
    def can_fix(self) -> bool:
        return True

    @override
    def fix(self) -> None:
        config = self.addon.read_fresh_config()
        self.addon.config_path.write_text(config.expandtabs(4), "utf-8")

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon
        i = addon.config.find("\t")
        if i >= 0:
            lineno = addon.config.count("\n", 0, i) + 1
            yield Finding(path=addon.config_path, lineno=lineno, message="No tabs allowed")


class IndentationRule(AddonRule):
    """Check that indentation uses multiples of four spaces."""

    @property
    @override
    def id(self) -> str:
        return "S002"

    @override
    def can_fix(self) -> bool:
        return True

    @override
    def fix(self) -> None:
        # Holy moly this is jank
        config = self.addon.read_fresh_config()
        config = re.sub(
            r"^(?: {4})*( {1,3})(?=\S)",
            lambda m: m[0].removesuffix(m[1]),
            config,
            count=0,
            flags=re.MULTILINE,
        )
        self.addon.config_path.write_text(config, "utf-8")

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon
        for m in re.finditer(r"^( +)", addon.config, re.MULTILINE):
            length = len(m[1])
            if length % 4 == 0:
                continue

            lineno = _lineno_from_content_match(addon.config, m)
            message = f"Expected indentation in multiples of 4, got {length}"
            yield Finding(path=addon.config_path, lineno=lineno, message=message)


class BracePlacementRule(AddonRule):
    """Check that opening braces are on the same line as their construct."""

    @property
    @override
    def id(self) -> str:
        return "S003"

    @override
    def can_fix(self) -> bool:
        return True

    @override
    def fix(self) -> None:
        config = self.addon.read_fresh_config()
        config = re.sub(r"(\S)\n\s*\{", lambda m: f"{m[1]} {{", config)
        self.addon.config_path.write_text(config, "utf-8")

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon
        for m in re.finditer(r"^\s*\{", addon.config, re.MULTILINE):
            lineno = _lineno_from_content_match(addon.config, m)
            message = "Open brace not inline with construct"
            yield Finding(path=addon.config_path, lineno=lineno, message=message)


class SingleLineCommentSpaceRule(AddonRule):
    """Check that single-line comments have a leading space."""

    @property
    @override
    def id(self) -> str:
        return "S004"

    @override
    def can_fix(self) -> bool:
        return True

    @override
    def fix(self) -> None:
        config = self.addon.read_fresh_config()
        config = re.sub(r"(?<!:)//(\S)", lambda m: f"// {m[1]}", config)
        self.addon.config_path.write_text(config, "utf-8")

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon
        for m in re.finditer(r"(?<!:)//(\S+)", addon.config, re.MULTILINE):
            lineno = _lineno_from_content_match(addon.config, m)
            message = f"Expected space at start of comment, got '{m[1]}'"
            yield Finding(path=addon.config_path, lineno=lineno, message=message)


class MaxLineLengthRule(AddonRule):
    """Check that config lines do not exceed the maximum length."""

    @property
    @override
    def id(self) -> str:
        return "S005"

    @override
    def can_fix(self) -> bool:
        return False

    @override
    def fix(self) -> None:
        raise NotImplementedError

    @override
    def lint(self) -> Iterator[Finding]:
        addon = self.addon
        line_length = 125
        for m in re.finditer(rf"^(.{{{line_length + 1},}})", addon.config, re.MULTILINE):
            length = len(m[1])
            lineno = _lineno_from_content_match(addon.config, m)
            message = f"Expected line length <= 100, got {length}"
            yield Finding(path=addon.config_path, lineno=lineno, message=message)


ADDON_RULES: list[type[AddonRule]] = [
    PboPrefixRule,
    CfgPatchesNameRule,
    DecadeLoadorderRule,
    SkipWhenMissingRule,
    MagazineWellPrefixRule,
    NoTabsRule,
    IndentationRule,
    BracePlacementRule,
    SingleLineCommentSpaceRule,
    MaxLineLengthRule,
]
PROJECT_RULES: list[type[ProjectRule]] = [
    RequiredVersionRule,
]


@dataclass(frozen=True, kw_only=True)
class LintResults:
    """Aggregated findings and fix counts from a lint run."""

    rule_findings: tuple[tuple[Rule, list[Finding]], ...]
    fixed: int

    @cached_property
    def total(self) -> int:
        """Return the total number of findings."""
        return sum(len(findings) for _, findings in self.rule_findings)

    @cached_property
    def fixable(self) -> int:
        """Return the number of findings that can be fixed automatically."""
        return sum(rule.can_fix() for rule, findings in self.rule_findings for _ in findings)


def _run_lints(ctx_factory: Callable[[], Context], *, fix: bool) -> LintResults:
    rule_findings = _run_lint_lap(ctx_factory())
    results = LintResults(fixed=0, rule_findings=rule_findings)
    if not fix:
        return results

    last_total = results.total
    fixed = 0
    for _ in range(3):
        fixable_rules = [rule for rule, findings in rule_findings if findings and rule.can_fix()]
        if not fixable_rules:
            break

        for rule in fixable_rules:
            rule.fix()

        rule_findings = _run_lint_lap(ctx_factory())

        total = LintResults(fixed=-1, rule_findings=rule_findings).total
        fixed += last_total - total
        last_total = total

    return LintResults(fixed=fixed, rule_findings=rule_findings)


def _run_lint_lap(ctx: Context) -> tuple[tuple[Rule, list[Finding]], ...]:
    rules: list[Rule] = [
        rule_cls(ctx=ctx, addon=addon) for addon in ctx.addons for rule_cls in ADDON_RULES
    ]
    rules.extend(rule_cls(ctx=ctx) for rule_cls in PROJECT_RULES)
    return tuple((rule, list(rule.lint())) for rule in rules)
