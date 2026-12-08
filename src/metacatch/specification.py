"""Classes and functions to manage metadata specifications"""

import sys
import re
import enum
import json
from html import escape
from importlib import resources
from datetime import datetime, timezone
from collections import defaultdict, ChainMap
import metacat.webapi as metacat #pylint: disable=import-error
from metacatch import config, keytypes, expression, fuzzy, __version__
from metacatch.keytypes import KeyType
from metacatch.config import EF, ES

synchronization = {}
categories = {}
conditions = {}
file_keys = {"name": str, "namespace": str}
meta_keys = {}
replaced_keys: dict[str, str] = {}
keys_by_length = defaultdict(set)

class SpecError(Exception):
    """Exception raised for errors in the metadata specification"""

class SpecVersion:
    """Class representing a metadata specification version of the form V.YY.MM.DD[p]"""
    def __init__(self, version: str):
        strings = version.split('.')
        # Extract the patch letter if it exists, and convert it to a number
        if len(strings[-1]) == 3 and not strings[-1].isdecimal():
            patch = ord(strings[-1][2]) - ord('a') + 1
            if patch < 1 or patch > 26:
                raise SpecError(
                    f"Specification patch must be a letter (a-z), got '{strings[-1][2]}'")
            strings[-1] = strings[-1][:2]
        else:
            patch = 0
        # Check that the segments are valid, and convert them to integers
        try:
            nums = [int(s) for s in strings]
        except ValueError:
            nums = []
        if not (
            len(nums) == 4 and nums[0] >= 0 and     # Major version is non-negative
            0 <= nums[1] <= 99 and                  # Year is (20)00 - (20)99
            1 <= nums[2] <= 12 and                  # Month is 01-12
            1 <= nums[3] <= 31 and                  # Day is 01-31
            all(len(s) == 2 for s in strings[1:])   # Make sure YY, MM, DD are two digits
        ):
            raise SpecError(
                f"Specification version must be of the form V.YY.MM.DD[p], got '{version}'")
        # Store the version as a tuple
        nums.append(patch)
        self.ver = tuple(nums)
        # Make sure the date is not in the future
        if self.date > datetime.now(timezone.utc):
            raise SpecError(
                f"Specification date {self.date.strftime('%y.%m.%d')} is in the future")

    def __repr__(self):
        """Return a string representation of the version"""
        return '.'.join(str(n) for n in self.ver)

    def __str__(self):
        """Return the version as a string"""
        out = '.'.join([str(self.ver[0])] + [f"{s:02d}" for s in self.ver[1:4]])
        if self.ver[4]:
            out += chr(ord('a') + self.ver[4] - 1)
        return out

    def __lt__(self, other):
        """Compare two versions"""
        return self.ver < other.ver

    def __eq__(self, other):
        """Compare two versions"""
        return self.ver == other.ver

    @property
    def major(self):
        """Return the major version number"""
        return self.ver[0]

    @property
    def date(self) -> datetime:
        """Return the date of the version as a string"""
        return datetime(2000 + self.ver[1], self.ver[2], self.ver[3], tzinfo=timezone.utc)

class Condition():
    """Class to represent a condition in the metadata specification"""
    def __init__(self, spec):
        if spec is True:
            self.expr = None
            self.category = None
        elif isinstance(spec, str):
            self.expr = expression.parse(spec)
            self.category = None
        elif isinstance(spec, dict):
            if "expression" in spec:
                self.expr = expression.parse(spec["expression"])
            else:
                self.expr = None
            self.category = spec.get("category", None)
        else:
            raise SpecError(f"Invalid condition specification: {repr(spec)}")
        self.keys = set()

    def add_key(self, key: str):
        """Add a key that depends on this condition"""
        self.keys.add(key)

    def errors(self):
        """Return a list of errors in the condition, if any"""
        errors = []
        if self.category is not None:
            if not isinstance(self.category, str):
                errors.append(f"Depends on invalid category {repr(self.category)}")
            elif self.category not in categories:
                errors.append(f"Depends on unknown category '{self.category}'")
            elif categories[self.category].required:
                errors.append(f"Depends on required category '{self.category}'")
        if self.expr is not None:
            ee = self.expr.errors(ChainMap(file_keys, meta_keys))
            if ee:
                errors.append(f"Invalid expression '{str(self.expr)}'\n  " + "\n  ".join(ee))
        return errors

    def __call__(self, metadata: dict) -> bool:
        """Evaluate the condition on a metadata dictionary"""
        if self.expr is None and self.category is None:
            return True
        if self.expr is not None and self.expr(metadata):
            return True
        if self.category is not None:
            return any(key.startswith(self.category) for key in metadata)
        return False

class CatType(enum.Enum):
    """Enum for category types"""
    DEFAULT     = enum.auto()
    OPEN        = enum.auto()
    RESTRICTED  = enum.auto()
    RETIRED     = enum.auto()

class Category():
    """Class to represent a category in the metadata specification"""
    def __init__(self, name: str, spec: dict|str|None = None):
        self.name = name
        self.required = False
        self.keys = set()
        self.children = []
        # If the spec is a string or None, treat it as a description
        if spec is None or isinstance(spec, str):
            spec = {"description": spec}
        # Otherwise, the spec should be a dictionary with a description and type
        elif not isinstance(spec, dict):
            raise SpecError(f"Invalid category specification: {repr(spec)}")
        # Load the spec, making sure the type is valid
        self.description = spec.pop("description", None)
        type_name = spec.pop("type", "default")
        try:
            self.type = CatType[type_name.upper()]
        except KeyError as e:
            raise SpecError(f"Invalid category type: {repr(type_name)}") from e
        # Make sure there are no extra keys in the spec
        if spec:
            raise SpecError(f"Unexpected keys in category specification: {repr(spec)}")
        # Make sure the category name is in the standard format
        if format_key(name) != name:
            if self.type in (CatType.DEFAULT, CatType.RETIRED):
                self.type = CatType.RETIRED
            else:
                raise SpecError(f"Illegal category '{name}' must be retired")
        # If this is a top-level category, we're done
        if (parent := self.parent) is None:
            return
        # Add subcategories to the parent category's children list
        parent.children.append(self)
        # If the parent is retired, this subcategory must also be retired
        if parent.type != CatType.RETIRED:
            return
        if self.type in (CatType.DEFAULT, CatType.RETIRED):
            self.type = CatType.RETIRED
            return
        raise SpecError(f"Cannot have a {type_name} subcategory '{name}' under a retired parent")

    @property
    def parent(self):
        """Return the parent category, if any"""
        if '.' not in self.name:
            return None
        par_name = self.name.rsplit('.', 1)[0]
        if (par_obj := categories.get(par_name, None)) is None:
            raise SpecError(f"Category '{self.name}' has undefined parent category '{par_name}'")
        return par_obj

    @property
    def open(self):
        """Return True if the category is open"""
        return self.type == CatType.OPEN

    @property
    def retired(self):
        """Return True if the category is retired"""
        return self.type == CatType.RETIRED

    def __lt__(self, other):
        """Order categories for display"""
        # Put required categories first
        if self.required != other.required:
            return self.required
        # Put retired categories last
        if self.retired != other.retired:
            return not self.retired
        # Otherwise, sort by name
        return self.name < other.name

    def require(self):
        """Mark the category as required"""
        if self.type == CatType.RETIRED:
            raise SpecError(f"Cannot set retired category '{self.name}' as required")
        self.required = True
        if self.parent is not None:
            self.parent.require()

    def add_key(self, key):
        """Add a key to the category"""
        cat, name = key.rsplit('.', 1)
        if cat != self.name:
            raise SpecError(f"Key '{key}' does not belong to category '{self.name}'")
        self.keys.add(name)

    @property
    def all_keys(self):
        """Return a list of all keys in the category and its subcategories"""
        out = set(self.name + '.' + k for k in self.keys)
        for child in self.children:
            out.update(child.all_keys)
        return out

    def validate_conditions(self) -> bool:
        """Validate conditional category requirements"""
        # * O R - keys required if other keys in the subcategory exist
        # O R R - subcategory & keys required if other keys in the parent category exist
        # Don't need to do anything for required or top-level categories
        if self.required or self.parent is None:
            return False
        cond_self = set()
        cond_parent = False
        # Loop through all keys in the category and subcategories
        for key in self.all_keys:
            # Skip keys that are not conditional requirements
            if (spec := meta_keys.get(key)) is None or not (cond_cat := spec.required_category):
                continue
            if cond_cat == self.name:
                cond_self.add(key)
            elif self.name.startswith(cond_cat + '.'):
                cond_parent = True
        # If any keys depend on the parent, they all have to
        if cond_self and cond_parent:
            par = self.name.rsplit('.', 1)[0]
            keys = "".join(f"\n  {k}" for k in sorted(cond_self))
            raise SpecError(
                f"Category-based requirement '{self.name}' promoted to '{par}' for keys:{keys}")
        # Return true if we found a dependency on the parent category
        return cond_parent

    def export(self):
        """Return a dictionary of the category's specification used by the MetaCat database"""
        # Start with basic spec information
        out = {
            "description":  self.description,
            "required":     self.required,
            "restricted":   self.type in (CatType.RESTRICTED, CatType.RETIRED),
            "keys":         {}
        }
        # If the category is retired, just return the spec with no keys
        if self.type == CatType.RETIRED:
            return out
        # Add spec version to the core category description
        if self.name == "core":
            out["description"] += f" (spec version {synchronization['client_spec']})"
        # In restricted sync mode, set default categories to restricted
        if self.type == CatType.DEFAULT and synchronization["restricted"]:
            out["restricted"] = True
        # In conditional sync mode, check if the category depends on the parent
        if synchronization["conditions"] and not self.required and self.parent is not None:
            out["required"] = self.validate_conditions()

        # Add key definitions
        for param in self.keys:
            name = f"{self.name}.{param}"
            key = meta_keys.get(name)
            # First deal with retired or replaced keys
            if key is None or key.retired:
                # Retired keys are only included in retired sync mode
                if not synchronization["retired"]:
                    continue
                # Create a description for replaced keys
                desc = key.description if key else f"Replaced by {replaced_keys[name]}"
                # Add a spec with just the description and an empty set of valid values
                out["keys"][param] = {
                    "description": desc,
                    "values": set()
                }
                continue
            # Next, figure out if the key is required, including conditions if enabled
            required = key.absolute
            if synchronization["conditions"] and (cond := key.required_category) is not None:
                required = cond == self.name or self.name.startswith(cond + '.')
            # Only include optional key definitions in optional sync mode
            if not required and not synchronization["optional"]:
                # If the category is restricted, still include the key name and description
                if out["restricted"]:
                    out["keys"][param] = {
                        "description": key.description
                    }
                continue
            # Othwise, add the key's specification to the category's specification
            spec = key.export()
            if required:
                spec["required"] = True
            out["keys"][param] = spec
        return out

    @property
    def sorted_keys(self) -> list[tuple]:
        """Return a list of key names and specs, sorted for display"""
        current = []
        replaced = []
        # Process the keys in alphabetical order
        for param in sorted(self.keys):
            name = f"{self.name}.{param}"
            if (key := meta_keys.get(name)) is None:
                replaced.append((name, None))
            else:
                current.append((name, key))
        # Sort current keys by spec, which should leave ties in alphabetical order
        return sorted(current, key=lambda x: x[1]) + replaced

    @property
    def n_active_keys(self) -> int:
        """Return the number of current or deprecated keys in the category and subcategories"""
        return sum(1 for k in self.all_keys if k in meta_keys and not meta_keys[k].retired)

    def html_nav(self) -> str:
        """Return an HTML navigation list entry for the category and its subcategories"""
        name = escape(self.name)
        status = "retired" if self.retired else "current"
        out = f'<li data-cat="{name}" data-status="{status}">'
        out += f'<a href="#cat_{name}"><span>{escape(self.name.rsplit(".", 1)[-1])}</span>'
        out += f'<span class="count">{self.n_active_keys}</span></a>'
        if self.children:
            out += "<ul>" + "".join(c.html_nav() for c in sorted(self.children)) + "</ul>"
        return out + "</li>\n"

    def html(self) -> str:
        """Return an HTML representation of the category, its keys, and its subcategories"""
        depth = self.name.count('.')
        level = min(depth + 2, 6)
        name = escape(self.name)
        status = "retired" if self.retired else "current"
        out = f'<section class="category depth-{depth}" id="cat_{name}" data-status="{status}">\n'
        # Header with the category name, badges, and description
        out += '<header class="cat-head">\n'
        prefix, _, leaf = self.name.rpartition('.')
        prefix_html = f'<span class="prefix">{escape(prefix)}.</span>' if prefix else ""
        out += f'<h{level} class="cat-name"><a href="#cat_{name}">{prefix_html}'
        out += f'{escape(leaf)}</a></h{level}>\n'
        badges = []
        if self.required:
            badges.append('<span class="badge req" title="Contains keys required for all '
                          'files">required</span>')
        if self.type == CatType.OPEN:
            badges.append('<span class="badge open" title="Keys not listed in the '
                          'specification may be added to this category">open</span>')
        elif self.type == CatType.RESTRICTED:
            badges.append('<span class="badge restricted" title="Only keys listed in the '
                          'specification may be used in this category">restricted</span>')
        elif self.type == CatType.RETIRED:
            badges.append('<span class="badge retired" title="This category is no longer '
                          'used">retired</span>')
            if format_key(name) != name:
                badges.append('<span class="badge illegal" title="This category name does not '
                            'follow the standard naming convention">illegal</span>')
        if badges:
            out += f'<span class="badges">{"".join(badges)}</span>\n'
        if self.description:
            out += f'<p class="cat-desc">{escape(self.description)}</p>\n'
        out += '</header>\n'
        # Keys in this category
        if self.keys:
            out += '<div class="keys">\n'
            for full, key in self.sorted_keys:
                if key is None:
                    out += replaced_key_html(full)
                else:
                    out += key.html(full)
            out += '</div>\n'
        # Subcategories
        if self.children:
            out += '<div class="subcats">\n'
            out += "".join(child.html() for child in sorted(self.children))
            out += '</div>\n'
        return out + '</section>\n'

class KeySpec:
    """Specification for a generic metadata key, see config/meta_keys.yaml for details"""
    desc = "generic metadata key"
    params = {"description", "required", "status", "type", "merge", "fixes", "checks", "default"}

    def __init__(self, spec: dict|None = None):
        if spec is None:
            spec = {}
            self.status = EF.KEY_UNKNOWN
        elif not spec:
            self.status = EF.KEY_SPEC | EF.KEY_DEPRECATED
        else:
            self.set_status(spec.get("status", "current"))
        self.description: str = spec.get("description", "")
        self.required = spec.get("required", False)
        if self.deprecated and self.absolute:
            raise SpecError("Deprecated keys cannot be absolute requirements")
        if self.retired and self.required:
            raise SpecError("Retired keys cannot be absolute or conditional requirements")
        if self.conditional and self.required not in conditions:
            raise SpecError(f"Unknown requirement condition '{self.required}'")
        self.type = KeyType(spec.get("type", None), spec.get("merge", None))
        self.fixes = spec.get("fixes", {})
        if any(not self.type.check(k) for k in self.fixes.values()):
            raise SpecError("Fixes contain values of the wrong type")
        if 'default' in spec:
            if not self.type.check(spec['default']):
                raise SpecError("Default value is of the wrong type")
            self.fixes[None] = spec['default']
        self.checks = self.set_checks(spec.get("checks", {}))
        bad_params = spec.keys() - self.params
        if len(bad_params) == 1:
            raise SpecError(f"Invalid parameter for {self.desc}: {repr(bad_params.pop())}")
        if bad_params:
            param_str = ", ".join(repr(p) for p in sorted(bad_params))
            raise SpecError(f"Invalid parameters for {self.desc}: {param_str}")

    def set_checks(self, checks: dict) -> list:
        """Load any extra checks for the key from the specification"""
        out = []
        for expr, msg in checks.items():
            severity = ES.CRITICAL
            for sev in (ES.CRITICAL, ES.ERROR, ES.WARNING, ES.INFO):
                if msg.startswith(sev.name):
                    severity = sev
                    msg = msg[len(sev.name)+1:].lstrip()
                    break
            out.append((expression.parse(expr), severity, msg))
        return out

    def set_status(self, status: str):
        """Set the status of the key"""
        statuses = {
            "current": EF.NONE,
            "deprecated": EF.KEY_DEPRECATED,
            "retired": EF.KEY_RETIRED
        }
        if (flag := statuses.get(status.lower(), None)) is None:
            raise SpecError(f"Invalid status '{status}': must be one of {list(statuses.keys())}")
        self.status = flag

    @property
    def current(self):
        """Return True if the key is current"""
        return not self.status & (EF.KEY_DEPRECATED | EF.KEY_RETIRED)

    @property
    def deprecated(self):
        """Return True if the key is deprecated"""
        return self.status & EF.KEY_DEPRECATED

    @property
    def retired(self):
        """Return True if the key is retired"""
        return self.status & EF.KEY_RETIRED

    @property
    def unknown(self):
        """Return True if the key is unknown"""
        return self.status & EF.KEY_UNKNOWN

    @property
    def absolute(self):
        """Return True if the key is an absolute requirement"""
        return self.required is True

    @property
    def conditional(self):
        """Return True if the key is a conditional requirement"""
        return isinstance(self.required, str)

    @property
    def condition_name(self) -> str:
        """Return the name of the requirement condition, if any"""
        if self.absolute:
            return "all"
        if self.conditional:
            return self.required
        return "no"

    @property
    def required_category(self):
        """Return the category that requires the key, if any"""
        if self.conditional:
            return conditions[self.required].category
        return None

    def __lt__(self, other):
        """Order keys for display"""
        # Put replaced keys (spec = None) last
        if other is None:
            return True
        # Put absolute requirements first
        if self.absolute != other.absolute:
            return self.absolute
        # Put conditional requirements next, in alphabetical order of the condition name
        if self.conditional != other.conditional:
            return self.conditional
        if self.required != other.required:
            return self.required < other.required
        # Put current and deprecated keys before retired keys
        if self.retired != other.retired:
            return not self.retired
        # Put current keys before deprecated keys
        if self.deprecated != other.deprecated:
            return not self.deprecated
        # Put keys with descriptions before those without
        if bool(self.description) != bool(other.description):
            return bool(self.description)
        # Put keys with types before those without
        if bool(self.type.type) != bool(other.type.type):
            return bool(self.type.type)
        # Otherwise, don't care about the order
        return False

    @property
    def default(self):
        """Return the default value for the key, if any"""
        return self.fixes.get(None, None)

    @property
    def options(self) -> list:
        """Return the list of valid options for the key, if any"""
        return [self.default] if self.default is not None else []

    def export(self) -> dict:
        """Return a dictionary of the key's specification used by the MetaCat database"""
        out = {}
        if self.description:
            out["description"] = self.description
        if (type_name := self.type.export()) != "any":
            out["type"] = type_name
        if self.absolute:
            out["required"] = True
        # If the key is retired, give it an empty set of valid values
        if self.retired:
            out["values"] = set()
            if not self.type.optionable:
                out.pop("type", None)
        return out

    def html_type(self) -> str:
        """Return an HTML representation of the key type"""
        return str(self.type)

    def html_search(self) -> str:
        """Return extra text (beyond name and description) that the page search should match"""
        return ""

    def html_extra(self) -> str:
        """Return extra HTML details shown below the key's description"""
        return ""

    def missing_info(self) -> int:
        """Return the number of descriptions (key and option) that users could suggest"""
        return int(not self.description) + int(self.type.type is None)

    def html_constraint(self) -> dict|None:
        """Return the key's value constraints (beyond its type) for the page's suggestion form"""
        return None

    def html_current(self) -> str:
        """Return the key's current definition as JSON, so suggestions can start from it"""
        status = "retired" if self.retired else "deprecated" if self.deprecated else "current"
        return json.dumps({
            "desc": self.description or "",
            "type": str(self.type),
            "status": status,
            "constraint": self.html_constraint(),
        })

    def html(self, name: str) -> str:
        """Return an HTML representation of the key"""
        if self.retired:
            status = "retired"
        elif self.deprecated:
            status = "deprecated"
        else:
            status = "current"
        required = "all" if self.absolute else "cond" if self.conditional else "no"
        text = f"{name} {self.description}".lower()
        search = f"{text} {self.html_search()}".lower()
        out = (f'<article class="key" id="key_{escape(name)}" data-status="{status}" '
               f'data-required="{required}" data-missing="{self.missing_info()}" '
               f'data-text="{escape(text)}" data-search="{escape(search)}">\n')
        # Key name, badges and type
        prefix, _, leaf = name.rpartition('.')
        out += '<div class="key-head">'
        out += (f'<a class="key-name" href="#key_{escape(name)}"><span class="prefix">'
                f'{escape(prefix)}.</span>{escape(leaf)}</a>')
        if self.absolute:
            out += '<span class="badge req" title="Required for all files">required</span>'
        elif self.conditional:
            cond = escape(self.required)
            out += (f'<a class="badge cond" href="#cond_{slug(self.required)}" '
                    f'title="Required for {cond} files">required for: {cond}</a>')
        if self.deprecated:
            if self.description:
                out += ('<span class="badge deprecated" title="Still accepted, but should no '
                        'longer be used">deprecated</span>')
            else:
                out += ('<span class="badge unknown" title="Still accepted, but missing a '
                        'proper specification">unknown</span>')
        elif self.retired:
            out += '<span class="badge retired" title="No longer accepted">retired</span>'
            if format_key(name) != name:
                out += ('<span class="badge illegal" title="This key name does not follow the '
                        'standard naming convention">illegal</span>')
        out += f'<code class="type">{escape(self.html_type())}</code>'
        out += '</div>\n'
        # Description, with a button to suggest changes to the key
        if self.description:
            desc = f'<p class="key-desc">{escape(self.description)}</p>'
        else:
            desc = '<p class="key-desc none">No description</p>'
        # The button is faded out for keys that are already fully specified
        faded = " faded" if self.missing_info() == 0 else ""
        desc += (f'<button type="button" class="edit-btn{faded}" data-edit="{escape(name)}" '
                 f'title="Suggest a change to this key">Suggest edit</button>')
        out += f'<div class="key-desc-row">{desc}</div>\n'
        meta = []
        if self.default is not None:
            meta.append(f'default <code>{escape(repr(self.default))}</code>')
        if meta:
            out += f'<p class="key-meta">{" · ".join(meta)}</p>\n'
        if self.checks:
            out += '<ul class="checks">\n'
            for expr, severity, msg in self.checks:
                sev = severity.name.lower()
                out += f'<li><span class="sev sev-{sev}">{sev}</span>'
                if msg:
                    out += f' {escape(msg)}'
                else:
                    out += f' ( <code>{escape(expr.source or str(expr))}</code> )'
                out += '</li>\n'
            out += '</ul>\n'
        out += self.html_extra()
        # Placeholder where the page script shows the suggestion form or a saved suggestion
        out += (f'<div class="key-edit" data-key="{escape(name)}" '
                f'data-current="{escape(self.html_current())}"></div>\n')
        return out + '</article>\n'

    def fix(self, value):
        """Get the fixed value for a key, if any"""
        try:
            return self.fixes.get(value, None)
        except TypeError:
            return None

    def convert(self, value) -> tuple[list, EF]:
        """Convert a value to the key's type, if possible"""
        try:
            converted = self.type.convert(value)
        except ValueError:
            return [], EF.VAL_TYPE
        # If the converted value is unchanged, return without any error flags
        if converted == value and type(converted) == type(value):
            return [converted], EF.NONE
        # Flag that the value was converted, and check if it was a type error
        errors = EF.VAL_CONVERTED
        if not self.type.check(value):
            errors |= EF.VAL_TYPE
        return [converted], errors

    def check(self, value) -> tuple[list, EF]:
        """Check if a value is valid for the key"""
        # First check for any known fixes for the value
        if (fixed := self.fix(value)) is not None:
            return [fixed], EF.VAL_REPLACED
        if value is None:
            return self.options, EF.VAL_NONE
        # Then check the type of the value
        converted, errors = self.convert(value)
        if not converted:
            return [], errors
        # Check the known fixes again for the converted value
        if (fixed := self.fix(converted[0])) is not None:
            return [fixed], errors | EF.VAL_REPLACED
        # Otherwise, return the converted value and any error flags
        return converted, errors

    def deconvert(self, value):
        """Deconvert a value from the key's type to a JSON-serializable type"""
        return self.type.deconvert(value)

    def merge(self, values) -> tuple[list, EF]:
        """Merge a list of values for the key using the key's merge method"""
        return self.type.merge(values)

    def describe(self, value) -> str:
        """Return a description of the key value"""
        return repr(value)

class BoolKeySpec(KeySpec):
    """Specification for a boolean metadata key"""
    desc = "boolean metadata key"
    params = KeySpec.params | {"values"}

    def __init__(self, spec: dict):
        # Pop fixes and defaults from the spec to avoid type checking errors
        fixes = spec.pop("fixes", {})
        if 'default' in spec:
            fixes[None] = spec.pop("default")
        # Do the normal KeySpec initialization
        super().__init__(spec)
        # Get the true and false values from the spec
        self.true, self.false = True, False
        self.set_values(spec.get("values", []))
        # Add the fixes to the key, making sure they are valid
        for bad, fix in fixes.items():
            if fix is True or fix == self.true:
                self.fixes[bad] = True
            elif fix is False or fix == self.false:
                self.fixes[bad] = False
            else:
                msg = "Default value" if bad is None else "Fixed values"
                true_str = "True" if self.true is True else f"True, {repr(self.true)}"
                false_str = "False" if self.false is False else f"False, {repr(self.false)}"
                raise SpecError(f"{msg} must be one of: {true_str}, {false_str}")

    def set_values(self, values: list):
        """Set the true and false values for the key"""
        # If no values are provided, use the default true and false values
        if not values:
            return
        if not isinstance(values, list) or len(values) != 2:
            raise SpecError("Values must be a list containing a true and false value")
        # If the values are actually booleans, we don't need to do anything
        if values[0] is True and values[1] is False or values[0] is False and values[1] is True:
            return
        # Figure out which value is which, and make sure we have a valid pair
        try:
            bool0 = self.type.convert(values[0])
            bool1 = self.type.convert(values[1])
        except ValueError as e:
            raise SpecError(f"Values {values} could not be converted to booleans") from e
        if bool0 == bool1:
            raise SpecError(f"Values {values} both evaluate to {bool0}")
        if bool0:
            self.true, self.false = values[0], values[1]
        else:
            self.true, self.false = values[1], values[0]
        # Flag that the key has custom values and needs to be deconverted
        self.status |= EF.VAL_CONVERTED

    @property
    def options(self) -> list:
        """Return the list of valid options for the key"""
        return [self.true, self.false]

    def export(self) -> dict:
        """Return a dictionary of the key's specification used by the MetaCat database"""
        # Get the generic key specification, and return it if the key is retired
        out = super().export()
        if self.retired:
            return out
        # If the key is actually represented as a boolean, we're done
        if self.true is True and self.false is False:
            return out
        # Otherwise, figure out the appropriate key type
        val_type = keytypes.server_type(self.true)
        if val_type != keytypes.server_type(self.false):
            out.pop("type", None)
        else:
            out["type"] = val_type
        # Add the set of valid values to the specification
        out["values"] = {self.true, self.false}
        return out

    def html_type(self) -> str:
        """Return an HTML representation of the key type"""
        return f"bool ({repr(self.true)}, {repr(self.false)})"

    def html_constraint(self) -> dict|None:
        """Return the key's custom true/false values, if any"""
        if self.true is True and self.false is False:
            return None
        return {"kind": "bool", "t": repr(self.true), "f": repr(self.false)}

    def check(self, value) -> tuple[list, EF]:
        """Check if a value is valid for the key"""
        # Check for None values first, since they are not valid booleans
        if value is None:
            return [self.true, self.false], EF.VAL_NONE
        # Check for actual boolean values or the custom true/false values
        if value is True or value == self.true:
            return [True], EF.NONE if self.true is True else EF.VAL_CONVERTED
        if value is False or value == self.false:
            return [False], EF.NONE if self.false is False else EF.VAL_CONVERTED
        # Check for any known fixes for the value
        if (fixed := self.fix(value)) is not None:
            return [fixed], EF.VAL_REPLACED
        # Try to convert the value to a boolean
        return self.convert(value)[0], EF.VAL_TYPE

    def deconvert(self, value):
        """Deconvert a value from the key's type to a JSON-serializable type"""
        if value is True:
            return self.true
        if value is False:
            return self.false
        raise ValueError(f"Cannot deconvert non-boolean value {repr(value)}")

    def describe(self, value) -> str:
        """Return a description of the key value"""
        if value:
            return f"True ({repr(self.true)})"
        return f"False ({repr(self.false)})"

class OptionKeySpec(KeySpec):
    """Specification for a metadata key with an explicit set of options"""
    desc = "metadata key with options"
    params = KeySpec.params | {"options", "warnings", "errors"}

    def __init__(self, spec: dict):
        if "min" in spec or "max" in spec or "pattern" in spec:
            raise SpecError("Explicit options lists override min/max/pattern specifications")
        super().__init__(spec)
        if not self.type.optionable:
            raise SpecError("Option lists are only valid for numeric or string keys")
        self.val_options = self.parse_options(spec.get("options", {}))
        self.old_options = self.parse_options(spec.get("warnings", {}))
        self.bad_options = self.parse_options(spec.get("errors", {}))
        if not self.val_options:
            raise SpecError("Option keys must have at least one valid option")
        if not (
            self.val_options.keys().isdisjoint(self.old_options)
            and self.val_options.keys().isdisjoint(self.bad_options)
            and self.old_options.keys().isdisjoint(self.bad_options)
        ):
            raise SpecError("Valid, deprecated, and invalid options must be disjoint")
        if not all (self.type.check(opt) for opt in self.val_options):
            raise SpecError("Options list contains values of the wrong type")
        if not all (self.type.check(opt) for opt in self.old_options):
            raise SpecError("Deprecated options list contains values of the wrong type")
        if self.default is not None and self.default not in self.val_options:
            raise SpecError(f"Default value ({repr(self.default)}) is not valid")

    def parse_options(self, spec: dict):
        """Parse a dictionary of options for the key"""
        if not isinstance(spec, dict):
            raise SpecError("Options must be dictionaries mapping values to descriptions")
        return {v: (d if d is not None else "") for v, d in spec.items()}

    @property
    def options(self) -> list:
        """Return the list of valid options for the key"""
        if (default := self.default) is None:
            return sorted(self.val_options)
        return [default] + sorted(self.val_options.keys() - {default})

    def export(self) -> dict:
        """Return a dictionary of the key's specification used by the MetaCat database"""
        # Get the generic key specification, and return it if the key is retired
        out = super().export()
        if self.retired:
            return out
        # Add the set of valid and deprecated options to the specification
        out["values"] = self.val_options.keys() | self.old_options.keys()
        return out

    def html_search(self) -> str:
        """Return option values and descriptions so the page search can match them"""
        opts = ChainMap(self.val_options, self.old_options, self.bad_options)
        return " ".join(f"{opt} {desc}" for opt, desc in opts.items())

    def html_constraint(self) -> dict|None:
        """Return all of the key's options with their status (current, deprecated, retired, or
        replaced, where replaced values are the key's fixes and carry the value they map to)"""
        options = []
        for opts, status in [
            (self.val_options, "current"),
            (self.old_options, "deprecated"),
            (self.bad_options, "retired"),
        ]:
            options += [{"value": v, "desc": d, "status": status} for v, d in sorted(opts.items())]
        options += [{"value": bad, "desc": "", "status": "replaced", "target": good}
                    for bad, good in self.value_fixes()]
        return {"kind": "options", "options": options}

    def value_fixes(self) -> list[tuple]:
        """Return the key's (bad value, replacement) fixes, sorted, excluding the default value"""
        return sorted(((k, v) for k, v in self.fixes.items() if k is not None),
                      key=lambda kv: repr(kv[0]))

    def missing_info(self) -> int:
        """Return the number of descriptions (key and option) that users could suggest"""
        n_opts = sum(1 for opts in (self.val_options, self.old_options)
                     for desc in opts.values() if not desc)
        return super().missing_info() + n_opts

    def html_option_row(self, opt, desc: str, status: str) -> str:
        """Return an HTML table row for one option"""
        missing = not desc and status != "retired" and not self.retired
        missing_attr = ' data-missing="1"' if missing else ''
        out = f'<tr data-status="{status}"{missing_attr}>'
        out += f'<td><code>{escape(repr(opt))}</code>'
        if opt == self.default:
            out += ' <span class="badge default">default</span>'
        if status != "current":
            out += f' <span class="badge {status}">{status}</span>'
        desc_html = escape(desc) if desc else '<span class="muted">&mdash;</span>'
        return out + f'</td><td>{desc_html}</td></tr>\n'

    def html_extra(self) -> str:
        """Return an HTML table of the key's options"""
        n_opts = len(self.val_options) + len(self.old_options)
        lbl = "1 option" if n_opts == 1 else f"{n_opts} options"
        if self.bad_options:
            lbl += f' <span class="muted">+ {len(self.bad_options)} retired</span>'
        if n_fixes := len(self.fixes) - (1 if None in self.fixes else 0):
            fix_lbl = "1 fix" if n_fixes == 1 else f"{n_fixes} fixes"
            lbl += f' <span class="muted">+ {fix_lbl}</span>'
        out = f'<details class="options"><summary>{lbl}</summary>\n<table>\n'
        # Put the default value first, then the rest in order of status
        if self.default is not None:
            out += self.html_option_row(self.default, self.val_options[self.default], "current")
        for opts, status in [
            (self.val_options, "current"),
            (self.old_options, "deprecated"),
            (self.bad_options, "retired"),
        ]:
            for opt, desc in sorted(opts.items()):
                if opt != self.default:
                    out += self.html_option_row(opt, desc, status)
        for bad, replacement in self.value_fixes():
            out += f'<tr data-status="retired"><td><code>{escape(repr(bad))}</code>'
            out += ' <span class="badge replaced">replaced</span>'
            desc_html = f"Replaced by <strong>{escape(repr(replacement))}</strong>"
            out += f'</td><td>{desc_html}</td></tr>\n'
        return out + '</table>\n</details>\n'

    def check(self, value) -> tuple[list, EF]:
        """Check if the value is valid according to the key's specification"""
        # Do standard type checking and conversion
        vals, errors = super().check(value)
        if not vals or errors & EF.VAL_NONE:
            return vals, errors
        value = vals[0]
        # If the value is retired, suggest the list of valid options
        if value in self.bad_options:
            return self.options, errors | EF.VAL_RETIRED
        # If the value is valid or deprecated, return the appropriate error flag
        for opts, err in [(self.val_options, EF.NONE), (self.old_options, EF.VAL_DEPRECATED)]:
            if value in opts:
                return [value], errors | err
        # If the key is invalid, suggest valid or deprecated options using fuzzy matching
        errors |= EF.VAL_INVALID
        good_opts = set(self.val_options) | set(self.old_options)
        matches = fuzzy.match(value, good_opts)
        for opts, err in [(self.val_options, EF.NONE), (self.old_options, EF.VAL_DEPRECATED)]:
            vals = [v for v,_ in matches if v in opts]
            if vals:
                return vals, errors | err
        # If we get here, give up and return all valid options
        return self.options, errors

    def describe(self, value) -> str:
        """Return a description for the value"""
        if value in self.val_options:
            return self.val_options[value]
        if value in self.old_options:
            return self.old_options[value]
        if value in self.bad_options:
            return self.bad_options[value]
        return ""

class ParamKeySpec(KeySpec):
    """Specification for a metadata key with a numeric range and/or regex pattern"""
    desc = "parametric metadata key"
    params = KeySpec.params | {"min", "max", "pattern"}

    def __init__(self, spec: dict):
        super().__init__(spec)
        self.min = spec.get("min", None)
        self.max = spec.get("max", None)
        self.pattern = spec.get("pattern", None)
        if self.min is not None:
            if not self.type.ordered:
                raise SpecError("Min value is only valid for numeric or string keys")
            if not self.type.check(self.min):
                raise SpecError(f"Minimum value ({repr(self.min)}) is the wrong type")
        if self.max is not None:
            if not self.type.ordered:
                raise SpecError("Max value is only valid for numeric or string keys")
            if not self.type.check(self.max):
                raise SpecError(f"Maximum value ({repr(self.max)}) is the wrong type")
        if self.pattern is not None:
            if self.type != str:
                raise SpecError("Pattern specification is only valid for string keys")
            if not isinstance(self.pattern, str):
                raise SpecError(f"Pattern specification ({repr(self.pattern)}) must be a string")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise SpecError(f"Min value ({repr(self.min)}) > max value ({repr(self.max)})")

    def export(self) -> dict:
        """Return a dictionary of the key's specification used by the MetaCat database"""
        # Get the generic key specification, and return it if the key is retired
        out = super().export()
        if self.retired:
            return out
        # Add the min, max, and pattern to the specification if they are defined
        if self.min is not None:
            out["min"] = self.min
        if self.max is not None:
            out["max"] = self.max
        if self.pattern is not None:
            out["pattern"] = self.pattern
        return out

    def html_constraint(self) -> dict|None:
        """Return the key's range and pattern, if any"""
        out = {"kind": "range"}
        for name in ("min", "max", "pattern"):
            if (val := getattr(self, name)) is not None:
                out[name] = val
        return out if len(out) > 1 else None

    def html_type(self) -> str:
        """Return an HTML representation of the key's type"""
        type_str = str(self.type)
        if self.pattern is not None:
            type_str += f" ~ {repr(self.pattern)}"
        if self.min is not None and self.max is not None:
            type_str += f" in [{repr(self.min)}, {repr(self.max)}]"
        elif self.min is not None:
            type_str += f" >= {repr(self.min)}"
        elif self.max is not None:
            type_str += f" <= {repr(self.max)}"
        return type_str

    def check(self, value) -> tuple[list, EF]:
        """Check if the value is valid according to the key's specification"""
        # Do standard type checking and conversion
        vals, errors = super().check(value)
        if not vals or errors & EF.VAL_NONE:
            return vals, errors
        # Check if the value is within the min/max range
        val = vals[0]
        if self.min is not None and val < self.min:
            return [self.min], errors | EF.VAL_MIN
        if self.max is not None and val > self.max:
            return [self.max], errors | EF.VAL_MAX
        # Check if the value matches the regex pattern
        if self.pattern is not None and not re.match(self.pattern, val):
            return [self.pattern], errors | EF.VAL_PATTERN
        # If we get here, the value passed all checks
        return [val], errors

# Functions for checking key names and finding key specifications

def format_key(key: str) -> str:
    """Convert a key to standard format"""
    chars = []
    # Convert to valid characters only
    for c in key:
        # Get character substitution, if any
        c = config.char_substitutions.get(c, c)
        # Letters must be lowercase
        if c.isalpha():
            chars.append(c.lower())
        # The first character of a segment must be a letter
        elif not chars or chars[-1] == '.':
            continue
        # Digits, underscores, and dots are allowed if they don't start a segment
        elif c.isdigit() or c in {'_', '.'}:
            chars.append(c)
        else:
            chars.append('_')
    # Remove trailing dots
    while chars and chars[-1] == '.':
        chars.pop()
    return ''.join(chars)

def key_chain(key: str) -> list[str]:
    """Get the chain of replacements for a given key"""
    chain = []
    while key := replaced_keys.get(key, ""):
        chain.append(key)
    return chain

def key_categories(key: str) -> list[str]:
    """Get the list of categories for a given key"""
    segments = key.split('.')
    return ['.'.join(segments[:i]) for i in range(len(segments)-1, 0, -1)]

def close_keys(key: str, value, init: str = "") -> list[tuple[str, int]]:
    """Return a list of (key, distance) tuples for close matches to the given key value pair"""
    matches = fuzzy.match_sorted(key, keys_by_length, init=init)
    # Check if any matches are replaced, and eliminate redundant matches
    match_dict = {}
    for match, dist in matches:
        if (chain := key_chain(match)):
            match = chain[-1]
            dist += len(chain)
        match_dict[match] = min(dist, match_dict.get(match, float('inf')))
    matches = sorted(match_dict.items(), key=lambda x: x[1])
    # Check for value errors and filter out matches with unrecoverable values
    errs = {m: meta_keys[m].check(value) for m,_ in matches}
    matches = [m for m in matches if len(errs[m[0]][0]) == 1]
    # If there is no ambiguity, return the results
    if len(matches) <= 1:
        return matches
    # Try to disambiguate filtering out bad matches in order of severity
    for condition in [
        lambda m: not meta_keys[m].retired,             # retired keys
        lambda m: not errs[m][1] & EF.VAL_RETIRED,      # retired values
        lambda m: not errs[m][1] & ~EF.VAL_DEPRECATED,  # value errors
        lambda m: meta_keys[m].current,                 # deprecated keys
        lambda m: not errs[m][1]                        # deprecated values
    ]:
        good_matches = [m for m in matches if condition(m[0])]
        if not good_matches:
            # If we have an initial match, it is OK to return an empty list of additional matches
            if init:
                return []
            # Otherwise, stop and return the matches we have so far
            return matches
        # If we have a single good match, return it
        if not init and len(good_matches) == 1:
            return good_matches
        # If we have multiple good matches, keep them and continue filtering
        matches = good_matches
    # Failed to disambiguate, return all remaining matches
    return matches

# Functions for loading and verifying the metadata specification

def define_category(category: str, spec: dict|str|None = None) -> Category:
    """Add a new category to the configuration"""
    # If this is a subcategory, make sure the parent category is defined first
    if '.' in category:
        define_category(category.rsplit('.', 1)[0])
    # Check if we're redefining an existing category
    if existing := categories.get(category, None):
        # If this is an auto-generated category with no spec, return the existing category
        if spec is None:
            return existing
        # Otherwise, redefining a category is an error
        raise SpecError(f"Redefining existing category '{category}'")
    # Create and return the new category
    new_category = Category(category, spec)
    categories[category] = new_category
    return new_category

def parse_key(spec: dict) -> KeySpec:
    """Parse a key specification from the config file and return a KeySpec object"""
    if spec.get("type", None) == "bool":
        return BoolKeySpec(spec)
    if "options" in spec or "warnings" in spec or "errors" in spec:
        return OptionKeySpec(spec)
    if "min" in spec or "max" in spec or "pattern" in spec:
        return ParamKeySpec(spec)
    return KeySpec(spec)

def retire_key(spec: dict, reason: str):
    """Set a key specification to retired, and make sure it is not required"""
    # Set status to retired, raising an error if it was explicitly set to something else
    if (status := spec.get("status", "retired")) != "retired":
        raise SpecError(f"{reason}, but has status '{status}'")
    spec["status"] = "retired"
    # Make sure the key is not required, raising an error if it is
    if (required := spec.get("required", False)):
        required = "all" if required is True else required
        raise SpecError(f"{reason}, but is required for '{required}' files")

def define_key(key: str, spec: dict|str|None):
    """Add a new metadata key to the configuration"""
    if key in meta_keys or key in replaced_keys:
        raise SpecError(f"Key '{key}' already exists")
    keys_by_length[len(key)].add(key)
    # Add the key to the appropriate category
    category = define_category(key.rsplit('.', 1)[0]) if '.' in key else categories[None]
    category.add_key(key)
    # String specifications indicate a direct replacement for the key
    if isinstance(spec, str):
        replaced_keys[key] = spec
        return
    # Make sure the specification is a dictionary, even if it is empty
    spec = spec if isinstance(spec, dict) else {}
    # If the key is malformed or in a retired category, make sure it is retired
    if format_key(key) != key:
        retire_key(spec, f"Key '{key}' is malformed")
    elif '.' not in key:
        retire_key(spec, f"Key '{key}' has no category")
    elif category.type == CatType.RETIRED:
        retire_key(spec, f"Key '{key}' is in a retired category")
    # Try to parse the key specification dictionary
    try:
        key_obj = parse_key(spec)
    except (SpecError, ValueError) as e:
        raise SpecError(f"Key '{key}': {e}") from e
    meta_keys[key] = key_obj
    # Link the key to the appropriate condition, if any
    if key_obj.absolute:
        conditions[None].add_key(key)
        category.require()
    elif key_obj.required:
        conditions[key_obj.required].add_key(key)

def verify_spec():
    """Check the metadata specification for errors and inconsistencies"""
    # Verify that all conditions are valid
    for cond, cond_obj in conditions.items():
        if errors := cond_obj.errors():
            raise SpecError(f"Condition '{cond}':\n  " + "\n  ".join(errors))
    # Verify that all categories are valid
    for cat in categories.values():
        cat.validate_conditions()
    # Verify that all replaced keys point to valid keys
    for key, sub in replaced_keys.items():
        chain = [key, sub]
        while sub in replaced_keys:
            if sub in chain[:-1]:
                raise SpecError(f"Key '{key}' replacement chain contains a loop {chain[1:]}")
            sub = replaced_keys[sub]
            chain.append(sub)
        if sub not in meta_keys:
            raise SpecError(f"Key '{key}' replacement chain ends on invalid key {chain[1:]}")
    # Verify that keys with checks have valid expressions
    for key, spec in meta_keys.items():
        for expr, _, _ in spec.checks:
            if errors := expr.errors(ChainMap({"self": spec}, file_keys, meta_keys)):
                raise SpecError(f"Key '{key}': check '{expr}':\n  " + "\n  ".join(errors))

def extract_field(spec_dict: dict, field: str, extras: list[str], name: str) -> dict:
    """Extract a field from the specification dictionary, including any extra fields"""
    out = spec_dict.pop(field, {})
    prefixes = {field + ' '} | {e.strip() + ' ' for e in extras}
    for extra in {k for k in spec_dict if any(k.startswith(p) for p in prefixes)}:
        key = extra.split(' ', 1)[1]
        if key in out:
            raise SpecError(f"Redefining existing {name} '{key}'")
        out[key] = spec_dict.pop(extra)
    return out

def load_categories(spec_dict: dict):
    """Load the category definitions from the specification"""
    cat_dict = extract_field(spec_dict, "CATEGORIES", ["CATEGORY"], "category")
    # Create a null category for malformed keys that don't have a valid category prefix
    categories[None] = Category("", {
        "description": "Null category for keys with invalid category prefixes",
        "type": "retired",
    })
    # Add categories in order, so that parents are defined before children
    for cat, spec in sorted(cat_dict.items()):
        define_category(cat, spec)

def load_conditions(spec_dict: dict):
    """Load the condition definitions from the specification"""
    conditions[None] = Condition(True)
    for cond, spec in extract_field(spec_dict, "CONDITIONS", ["CONDITION"], "condition").items():
        if cond == "all":
            raise SpecError("Condition name 'all' is reserved for absolute requirements")
        conditions[cond] = Condition(spec)

def server_spec_version() -> SpecVersion:
    """
    Get the MetaCat server specification version from the core category description
    The description should look like "description (spec version V.YY.MM.DD)"
    """
    client = metacat.MetaCatClient()
    core = client.get_category("core")
    if (
        isinstance(core, dict) and
        (core_desc := core.get("description", None)) is not None and
        "(" in core_desc and core_desc.endswith(")")
    ):
        ver_str = core_desc.rsplit(" ", 1)[-1].rstrip(")")
        try:
            return SpecVersion(ver_str)
        except SpecError:
            pass
    return SpecVersion("0.00.01.01")

def load_synchronization(spec_dict: dict):
    """Load the synchronization information from the specification"""
    if (spec := spec_dict.pop("SYNCHRONIZATION", None)) is None:
        raise SpecError("Specification is missing the SYNCHRONIZATION dictionary")
    client_ver = SpecVersion(spec.pop("version"))
    synchronization["client_spec"] = client_ver
    # Get the synchronization flags, and raise an error if any are missing
    for field in ["optional", "retired", "restricted", "conditions"]:
        if (flag := spec.pop(field, None)) is None:
            raise SpecError(f"Specification is missing SYNCHRONIZATION flag '{field}'")
        synchronization[field] = flag
    # Warn if there are any extra fields in the synchronization dictionary
    if spec:
        raise SpecError(f"Specification has unknown SYNCHRONIZATION flags: {list(spec.keys())}")
    # Make sure the spec version is compatible with the package version
    pkg_major = int(__version__.split('.', 1)[0])
    if client_ver.major != pkg_major:
        raise SpecError(f"MetaCatch package version {__version__} is incompatible with "
                        f"specification version {client_ver}")
    # Make sure the spec version is up to date with the MetaCat server version
    server_ver = server_spec_version()
    if client_ver < server_ver:
        raise SpecError(f"Local specification version {client_ver} is out of date with "
                        f"MetaCat server version {server_ver}")
    synchronization["server_spec"] = server_ver

def export() -> dict:
    """Convert the current specification to a dictionary for export to the MetaCat server"""
    out = {}
    retired = set()
    optional = set()
    for name, cat in categories.items():
        if name is None:
            continue
        spec = cat.export()
        # Skip retired categories if the synchronization flag is not set
        if cat.type == CatType.RETIRED:
            if not synchronization["retired"]:
                retired.add(name)
                continue
        # Skip optional categories if the synchronization flag is not set
        elif not spec["required"] and not synchronization["optional"]:
            optional.add(name)
            continue
        # Otherwise, add the category to the output dictionary
        out[name] = spec
    if retired:
        cats = "\n  ".join(sorted(retired))
        print(f"Skipping {len(retired)} retired categories:\n  {cats}")
    if optional:
        cats = "\n  ".join(sorted(optional))
        print(f"Skipping {len(optional)} optional categories:\n  {cats}")
    return out

# Where suggestions submitted from the HTML page are sent (as a prefilled GitHub issue)
ISSUE_URL = "https://github.com/DUNE/MetaCatch/issues/new"

def slug(text: str) -> str:
    """Convert arbitrary text (e.g. a condition name) into a string usable as an HTML id"""
    return re.sub(r'[^A-Za-z0-9_.]+', '-', text).strip('-').lower()

def replaced_key_html(name: str) -> str:
    """Return an HTML representation of a key that has been replaced by another key"""
    target = replaced_keys[name]
    prefix, _, leaf = name.rpartition('.')
    text = f"{name} {target}".lower()
    out = (
        f'<article class="key replaced" id="key_{escape(name)}" data-status="replaced" '
        f'data-required="no" data-text="{escape(text)}" data-search="{escape(text)}">\n'
        f'<div class="key-head"><a class="key-name" href="#key_{escape(name)}">'
        f'<span class="prefix">{escape(prefix)}.</span>{escape(leaf)}</a>'
    )
    if format_key(name) != name:
        out += '<span class="badge illegal">illegal</span>'
    out += (
        f'<span class="badge replaced">replaced</span></div>\n'
        f'<p class="key-desc">Replaced by <a class="key-link" href="#key_{escape(target)}">'
        f'{escape(target)}</a></p>\n</article>\n'
    )
    return out

def conditions_html() -> str:
    """Return an HTML table describing the conditional requirements"""
    out = '<table class="conditions">\n<thead><tr><th>Condition</th><th>Applies when</th>'
    out += '<th class="num">Keys</th></tr></thead>\n<tbody>\n'
    rows = [("all", None)] + sorted((k, v) for k, v in conditions.items() if k is not None)
    for name, cond in rows:
        if cond is None:
            when = "Always: these keys are required for every file"
            n_keys = len(conditions[None].keys)
        else:
            parts = []
            if cond.expr is not None:
                parts.append(f"<code>{escape(cond.expr.source or str(cond.expr))}</code>")
            if cond.category is not None:
                cat = escape(cond.category)
                parts.append(f'any key in <a href="#cat_{cat}"><code>{cat}.*</code></a> is present')
            when = " <em>or</em> ".join(parts)
            n_keys = len(cond.keys)
        out += (f'<tr id="cond_{slug(name)}"><td><span class="badge '
                f'{"req" if cond is None else "cond"}">{escape(name)}</span></td>'
                f'<td>{when}</td><td class="num">{n_keys}</td></tr>\n')
    return out + '</tbody>\n</table>\n'

def html() -> str:
    """Convert the specification to a standalone HTML page for display in a web browser"""
    top_cats = sorted(cat for name, cat in categories.items() if name is not None and '.' not in name)
    # Count the keys by status for the summary
    counts = defaultdict(int)
    for key in meta_keys.values():
        if key.retired:
            counts["retired"] += 1
        elif key.deprecated:
            counts["deprecated"] += 1
        else:
            counts["current"] += 1
        if key.absolute:
            counts["required"] += 1
        # Missing details on retired keys are counted separately, since they matter less
        counts["missing_retired" if key.retired else "missing"] += key.missing_info()
    counts["missing"] += 0           # Make sure the page fields exist even when zero
    counts["missing_retired"] += 0
    counts["replaced"] = len(replaced_keys)
    counts["categories"] = sum(1 for name, cat in categories.items()
                               if name is not None and not cat.retired)
    # Fill in the page template
    template = resources.files(__package__).joinpath("config", "spec_page.html")
    page = template.read_text(encoding="utf-8")
    fields = {
        "VERSION":      escape(str(synchronization.get("client_spec", "unknown"))),
        "GENERATED":    datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "PKG_VERSION":  escape(__version__),
        "ISSUE_URL":    ISSUE_URL,
        "NAV":          "".join(cat.html_nav() for cat in top_cats),
        "CONDITIONS":   conditions_html(),
        "CATEGORIES":   "".join(cat.html() for cat in top_cats),
    }
    fields.update({f"N_{k.upper()}": str(v) for k, v in counts.items()})
    for field, value in fields.items():
        page = page.replace(f"{{{{{field}}}}}", value)
    return page

def write_html(path: str):
    """Write the specification as a standalone HTML page"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(html())

def load():
    """Load the spec from the specification.yaml file"""
    spec_dict = config.read("specification.yaml")
    try:
        load_synchronization(spec_dict)
        load_categories(spec_dict)
        load_conditions(spec_dict)
        for key, spec in spec_dict.items():
            define_key(key, spec)
        verify_spec()
    except SpecError as e:
        print(f"SpecError: {e}")
        sys.exit(1)

# Initialization

if not meta_keys:
    load()
