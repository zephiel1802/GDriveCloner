"""
Duplicate analysis for Drive items. Pure functions (no API calls).
"""
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import combinations

FOLDER_MIME = "application/vnd.google-apps.folder"

# Words that only mark a volume / chapter, not part of the title
_VOLUME_WORDS = {"tap", "vol", "volume", "chap", "chapter", "chuong", "quyen", "cuon", "ch", "v", "t"}
_SIMILARITY = 0.85
_COMMON_TOKEN_LIMIT = 200
_MAX_GROUPS = 500


def parse_name(name: str, is_folder: bool) -> tuple[str, tuple]:
    """Return (title, numbers): 'Đôrêmon - Tập 01 [HD].cbz' -> ('doremon', (1,))."""
    if not is_folder:
        name = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)
    s = unicodedata.normalize("NFD", name.lower().replace("đ", "d"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    stripped = re.sub(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}", " ", s)
    if stripped.strip(" -_."):
        s = stripped
    numbers = tuple(int(n) for n in re.findall(r"\d+", s))
    words = [w for w in re.findall(r"[^\W\d_]+", s) if w not in _VOLUME_WORDS]
    return " ".join(words), numbers


def _is_similar(a: str, b: str) -> bool:
    a2, b2 = a.replace(" ", ""), b.replace(" ", "")
    if a2 == b2:
        return True
    m = SequenceMatcher(None, a2, b2)
    return m.real_quick_ratio() >= _SIMILARITY and m.quick_ratio() >= _SIMILARITY and m.ratio() >= _SIMILARITY


def _similar_groups(entries: list[tuple]) -> list[list[dict]]:
    """entries: (title, numbers, item). Numbers must match exactly, titles fuzzily."""
    blocks = defaultdict(list)
    for i, (title, numbers, _) in enumerate(entries):
        joined = title.replace(" ", "")
        for key in set(title.split()) | {"^" + joined[:3], "$" + joined[-3:]}:
            blocks[(numbers, key)].append(i)

    neighbours = defaultdict(set)
    checked = set()
    for members in blocks.values():
        if len(members) > _COMMON_TOKEN_LIMIT:
            # too common to compare pairwise: only group identical titles
            same = defaultdict(list)
            for i in members:
                same[entries[i][0]].append(i)
            for ids in same.values():
                for i in ids[1:]:
                    neighbours[ids[0]].add(i)
                    neighbours[i].add(ids[0])
            continue
        for i, j in combinations(members, 2):
            if (i, j) in checked:
                continue
            checked.add((i, j))
            if _is_similar(entries[i][0], entries[j][0]):
                neighbours[i].add(j)
                neighbours[j].add(i)

    groups, used = [], set()
    for i in sorted(neighbours):
        if i in used:
            continue
        group = [i] + sorted(neighbours[i] - used - {i})
        if len(group) > 1:
            used.update(group)
            groups.append([entries[k][2] for k in group])
    return groups


_COPY_NAME = re.compile(r"^(copy of |bản sao của )| - copy\b|\(\d+\)(\.\w+)?$", re.IGNORECASE)


def _keep_priority(f: dict) -> tuple:
    """Lowest sorts first = the copy to keep: original name, visible folder, shallow path."""
    hidden = any(part.startswith(".") for part in f["path"].split("/"))
    return bool(_COPY_NAME.search(f["name"])), hidden, f["path"].count("/"), len(f["path"]), f["name"]


def _empty_folders(folders: list[dict], files_parents: set) -> list[dict]:
    """
    Topmost folders whose whole subtree holds no file. folders is in discovery order
    (parents first). A folder owned by someone else counts as content.
    """
    not_empty = set(files_parents)
    for f in reversed(folders):
        if not f["owned"] or f["id"] in not_empty:
            not_empty.update((f["id"], f["parent_id"]))
    empty = {f["id"]: f for f in folders if f["id"] not in not_empty}
    top_of, result = {}, {}
    for f in folders:
        if f["id"] not in empty:
            continue
        top = top_of.get(f["parent_id"])
        if top is None:
            top_of[f["id"]] = f["id"]
            result[f["id"]] = dict(f, subfolders=0)
        else:
            top_of[f["id"]] = top
            result[top]["subfolders"] += 1
    return sorted(result.values(), key=lambda f: (f["path"], f["name"]))


def listed_items(result: dict) -> dict:
    """id -> owned, non-root item, for everything shown in a scan result."""
    pending = [v for k, v in result.items() if k not in ("scanned", "totals", "exact_sizes")]
    found = {}
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif "folders" in node:  # overlap pair
            pending.extend(node["folders"])
        elif node.get("parent_id") and node.get("owned", True):
            found[node["id"]] = node
    return found


def analyze(items: list[dict], root_id: str, root_name: str) -> tuple[dict, dict]:
    """
    items: flat list of {id, name, mimeType, parents, md5Checksum?, size?}.
    Only items below root_id are analyzed; duplicates only among items the user owns.
    Returns (result for the UI, full untruncated groups used for deletion).
    """
    children = defaultdict(list)
    for it in items:
        for parent in it.get("parents", [])[:1]:
            children[parent].append(it)

    paths = {root_id: root_name}
    names = {root_id: root_name}
    folders, files = [], []
    ancestors = {root_id: []}  # folder ids from the scan root down to each folder
    files_parents = set()  # folders holding any non-folder item, owned or not
    stack = [root_id]
    while stack:
        parent = stack.pop()
        for it in children.get(parent, []):
            entry = {
                "id": it["id"],
                "name": it["name"],
                "parent_id": parent,
                "path": paths[parent],
                "ancestors": ancestors[parent],
                "size": int(it.get("size") or 0),
                "md5": it.get("md5Checksum"),
                "owned": it.get("ownedByMe", True),
            }
            if it["mimeType"] == FOLDER_MIME:
                if it["id"] in paths:
                    continue
                paths[it["id"]] = f"{paths[parent]}/{it['name']}"
                names[it["id"]] = it["name"]
                ancestors[it["id"]] = ancestors[parent] + [it["id"]]
                folders.append(entry)
                stack.append(it["id"])
            else:
                files_parents.add(parent)
                if entry["owned"]:
                    files.append(entry)

    # 1. Identical content
    by_md5 = defaultdict(list)
    for f in files:
        if f["md5"] and f["size"]:
            by_md5[(f["md5"], f["size"])].append(f)
    exact = [g for g in by_md5.values() if len(g) > 1]
    for group in exact:
        group.sort(key=_keep_priority)
    exact.sort(key=lambda g: g[0]["size"] * (len(g) - 1), reverse=True)

    # 2. Folder pairs sharing most of their files
    contents = defaultdict(set)
    for key, group in by_md5.items():
        for f in group:
            contents[f["parent_id"]].add(key)
    shared = defaultdict(int)
    for group in by_md5.values():
        parents = sorted({f["parent_id"] for f in group})
        if len(parents) <= 20:  # skip filler such as credit pages
            for pair in combinations(parents, 2):
                shared[pair] += 1
    folder_info = {f["id"]: f for f in folders}
    folder_info[root_id] = {"id": root_id, "name": root_name, "path": ""}
    overlap = []
    for (a, b), n in shared.items():
        smaller = min(len(contents[a]), len(contents[b]))
        if n >= 2 and n / smaller >= 0.5:
            overlap.append({
                "shared": n,
                "folders": [dict(folder_info[x], file_count=len(contents[x])) for x in (a, b)],
            })
    overlap.sort(key=lambda o: o["shared"], reverse=True)

    # 3 & 4. Similar names
    def title_of(entry, is_folder):
        title, numbers = parse_name(entry["name"], is_folder)
        if not title:  # 'Tập 1' alone: qualify with the series (parent) name
            title = parse_name(names[entry["parent_id"]], True)[0]
        return title, numbers

    folder_entries = [(*title_of(f, True), f) for f in folders if f["owned"]]
    similar_folders = _similar_groups([e for e in folder_entries if e[0] or e[1]])

    # Files are compared inside one folder only: same volume number is suspicious
    # even when the titles differ completely (e.g. translated vs original title).
    by_volume = defaultdict(list)
    by_title = defaultdict(list)
    for f in files:
        title, numbers = parse_name(f["name"], False)
        if numbers:
            by_volume[(f["parent_id"], numbers)].append(f)
        elif title:
            by_title[f["parent_id"]].append((title, numbers, f))
    similar_files = [g for g in by_volume.values() if len(g) > 1]
    for entries in by_title.values():
        similar_files.extend(_similar_groups(entries))
    # drop groups already fully explained by identical content
    similar_files = [g for g in similar_files if len({f["md5"] or f["id"] for f in g}) > 1]
    similar_files.sort(key=lambda g: (g[0]["path"], g[0]["name"]))

    empty = _empty_folders(folders, files_parents)

    sections = {
        "empty_folders": empty,
        "exact_files": exact,
        "overlap_folders": overlap,
        "similar_folders": similar_folders,
        "similar_files": similar_files,
    }
    result = {
        "scanned": {"files": len(files), "folders": len(folders)},
        "totals": {k: len(v) for k, v in sections.items()},
        "exact_sizes": [[g[0]["size"], len(g) - 1] for g in exact],
        **{k: v[:_MAX_GROUPS] for k, v in sections.items()},
    }
    return result, {"exact_files": exact, "empty_folders": empty}
