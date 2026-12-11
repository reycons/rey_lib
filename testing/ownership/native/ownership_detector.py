"""C5 checks approved ownership against Astroid's Python class model."""

from dataclasses import dataclass
from pathlib import Path

from astroid import MANAGER, modutils, nodes
from astroid.exceptions import InferenceError, MroError
from astroid.util import safe_infer


@dataclass(frozen=True)
class ApprovedOwnership:
    """Owner authority for one method, using Astroid qualified class names."""

    method: str
    owner: str
    source: str
    specializations: tuple[str, ...] = ()
    must_inherit: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfirmedViolation:
    method: str
    owner: str
    classes: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class SemanticReview:
    method: str
    owner: str
    classes: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class ReviewCandidate:
    """Same-name declarations with a proven common ancestor, for inspection."""

    method: str
    ancestor: str
    classes: tuple[str, ...]


@dataclass(frozen=True)
class OwnershipVerdict:
    violations: tuple[ConfirmedViolation, ...]
    reviews: tuple[SemanticReview, ...]
    unresolved: tuple[str, ...]
    contract_count: int

    @property
    def passed(self) -> bool:
        return (self.contract_count > 0
                and not (self.violations or self.reviews or self.unresolved))


class OwnedBehaviourDetector:
    """Apply Rey's ownership contracts within one isolated Python source revision."""

    def __init__(self, root: Path) -> None:
        self.classes: dict[str, nodes.ClassDef] = {}
        for path in sorted(root.resolve().rglob("*.py")):
            name = ".".join(modutils.modpath_from_file(str(path)))
            module = MANAGER.ast_from_file(str(path), name, fallback=False, source=True)
            for klass in module.nodes_of_class(nodes.ClassDef):
                identity = klass.qname()
                if identity in self.classes:
                    raise ValueError(f"multiple declarations for {identity!r}")
                self.classes[identity] = klass

    def lineage(self, klass: nodes.ClassDef) -> tuple[nodes.ClassDef, ...] | None:
        """Use Astroid's MRO only where its base inferences establish a lineage."""
        try:
            order = tuple(klass.mro())
            for ancestor in order:
                indexed = self.classes.get(ancestor.qname())
                if indexed is not None and indexed.root().file != ancestor.root().file:
                    return None
                for base in ancestor.bases:
                    inferred = safe_infer(base)
                    if not isinstance(inferred, nodes.ClassDef) or inferred not in order:
                        return None
        except (InferenceError, MroError):
            return None
        return order

    def candidates(self) -> tuple[ReviewCandidate, ...]:
        """Collect structural review leads without comparing implementations."""
        groups: dict[tuple[str, str], set[str]] = {}
        for klass in self.classes.values():
            for ancestor in self.lineage(klass) or ():
                if ancestor.qname() in self.classes:
                    for method in klass.mymethods():
                        groups.setdefault((method.name, ancestor.qname()), set()).add(klass.qname())
        return tuple(ReviewCandidate(method, ancestor, tuple(sorted(members)))
                     for (method, ancestor), members in sorted(groups.items()) if len(members) > 1)

    def verdict(self, approved: list[ApprovedOwnership]) -> OwnershipVerdict:
        """Judge the supplied contracts and their relevant classes."""
        violations = []
        reviews = []
        unresolved: set[str] = set()
        for contract in approved:
            named = {contract.owner, *contract.must_inherit, *contract.specializations}
            missing = named.difference(self.classes)
            if missing:
                raise ValueError(f"approved identities outside the analysed classes: {sorted(missing)}")
            forbidden: list[str] = []
            pending: list[str] = []
            for identity, klass in sorted(self.classes.items()):
                declares = contract.method in klass.locals
                if identity not in named and not declares:
                    continue
                order = self.lineage(klass)
                if order is None:
                    unresolved.add(identity)
                    continue
                if identity == contract.owner:
                    if not declares:
                        unresolved.add(f"{identity}.{contract.method}")
                    continue
                if not any(base.qname() == contract.owner for base in order[1:]):
                    if identity in named:
                        raise ValueError(f"{identity!r} is not a descendant of {contract.owner!r}")
                    continue
                if identity in contract.specializations:
                    continue
                if identity in contract.must_inherit:
                    declaring_owner = next((base.qname() for base in order
                                           if contract.method in base.locals), None)
                    if declaring_owner not in (contract.owner, *contract.specializations):
                        forbidden.append(identity)
                elif declares:
                    pending.append(identity)
            if forbidden:
                violations.append(ConfirmedViolation(contract.method, contract.owner,
                                                     tuple(forbidden), contract.source))
            if pending:
                reviews.append(SemanticReview(contract.method, contract.owner,
                                              tuple(pending), contract.source))
        return OwnershipVerdict(tuple(violations), tuple(reviews), tuple(sorted(unresolved)),
                                len(approved))
