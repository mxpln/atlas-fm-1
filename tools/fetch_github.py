#!/usr/bin/env python3
"""Find every FM-1 firmware on GitHub and refresh the activity of the curated ones.

    GITHUB_TOKEN=$(gh auth token) python3 tools/fetch_github.py

Writes
  data/github-meta.json  last push, stars, archived flag of the repos in data/firmwares.json
  data/releases.json     every repo that really holds a .fwsc firmware file (release asset or file in the repo)
  data/fwsc-cache.json   what each repo's file tree said at which commit, so unchanged repos are not asked again

GitHub is the only source: repository search (forks included), the links in aroum/fm1-custom-fw and the
repo names in 2bbb/fm1-firmware-collection, whose scripts/catalog.py (MIT) showed where to look.
Nothing is written unless the whole run succeeds. Standard library only.
"""
import concurrent.futures, datetime as dt, json, os, pathlib, re, sys, time
import urllib.error, urllib.parse, urllib.request

root = pathlib.Path(__file__).resolve().parents[1]
TOKEN = os.environ.get("GITHUB_TOKEN") or sys.exit("set GITHUB_TOKEN, e.g. GITHUB_TOKEN=$(gh auth token)")
SINCE = "2026-07-01"  # the scene started July 2026
SEARCHES = ["fm-1 firmware", "fm1 firmware", "fm1 synth", "fm-1 sloop", "fm-1 groovebox", "m-vave", "mvave",
            "felucca", "fwsc", "topic:fm-1", "topic:fm1", "topic:m-vave"]
LISTS = ["https://raw.githubusercontent.com/aroum/fm1-custom-fw/HEAD/README.md",
         "https://raw.githubusercontent.com/2bbb/fm1-firmware-collection/HEAD/catalog/firmwares.json"]
DEVICE = re.compile(r"fm[-_ ]?1(?!\d)|m-?vave|felucca", re.I)
# the same vendor's guitar pedals and bigger keyboard also use .fwsc
OTHER = re.compile(r"black ?box|openpocket|pocket[- ]?(x|amp|onyx)\b|tank-?g|smk-?37", re.I)
# repos that carry other people's .fwsc files, or use them, without being a firmware ..
TOOL = re.compile(r"emulat|simulat|librarian|awesome|curated|collection|mirror|director(y|ies)|converted|flasher|uploader|"
                  r"downloader|unbrick|recover|back ?up|switch(er|ing)|installer|manager|catalog|resource|patch(er|ing)|"
                  r"tools?\b|toolkit|editor|migrate|reverse engineer|\bsite\b|website|\bdocs\b|\bguide\b|every .*firmware|template|sandbox", re.I)
# .. unless they say they are one
FIRMWARE = re.compile(r"\b(firmware|sequencer|drum machine|groovebox|synth(esi[sz]er)?)s? (for|based|built|that|turning)\b|"
                      r"\b(is|in|as) (an? )?([\w-]+ ){0,4}firmware\b|"
                      r"\b(custom|alternative|replacement|open[- ]source|sampler|rhythm|drum|synth|ambient) ([\w-]+ ){0,2}firmware\b"
                      r"(?! (manager|tool|switch|download|collection|installer|flasher|director|hub))", re.I)

def fetch(url, body=None):
    hdr = {"User-Agent": "fm1-atlas"}
    if url.startswith("https://api.github.com/"):
        hdr |= {"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json"}
    for attempt in range(5):
        wait = 5 * 2 ** attempt
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr, data=body), timeout=60) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in (403, 429, 500, 502, 503, 504) or attempt == 4: raise
            if e.headers.get("X-RateLimit-Remaining") == "0":
                wait = int(e.headers.get("X-RateLimit-Reset", "0")) - time.time() + 2
                if wait > 900: raise  # hourly quota used up: give up instead of sitting in CI
            elif (e.headers.get("Retry-After") or "").isdigit(): wait = int(e.headers["Retry-After"])
        except OSError:
            if attempt == 4: raise
        time.sleep(max(wait, 1))

def api(path, body=None):
    return json.loads(fetch("https://api.github.com/" + path, body))

def search(query, first, last):
    """All hits created between two dates. GitHub returns 1000 at most, so a bigger range is cut in half."""
    q = urllib.parse.quote(f"{query} fork:true created:{first}..{last}")
    for page in range(1, 11):
        j = api(f"search/repositories?per_page=100&page={page}&q={q}")
        time.sleep(2.1)  # 30 searches a minute
        if j["total_count"] > 1000 and first < last:
            mid = first + (last - first) // 2
            yield from search(query, first, mid)
            yield from search(query, mid + dt.timedelta(days=1), last)
            return
        yield from j["items"]
        if len(j["items"]) < 100: return

FIELDS = """nameWithOwner description isArchived stargazerCount pushedAt createdAt
  parent { nameWithOwner description } licenseInfo { spdxId } defaultBranchRef { target { oid } }
  repositoryTopics(first: 20) { nodes { topic { name } } }
  releases(first: 10, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { tagName isDraft releaseAssets(first: 50) { nodes { name } } } }"""

def metadata(repos):
    """{repo: info, or None when it is gone}, 25 repos per GraphQL request."""
    out = {}
    for i in range(0, len(repos), 25):
        batch = repos[i:i+25]
        q = "query {" + "\n".join(f"r{n}: repository(owner: {json.dumps(r.split('/')[0])}, name: {json.dumps(r.split('/')[1])}) {{{FIELDS}}}"
                                  for n, r in enumerate(batch)) + "}"
        j = api("graphql", json.dumps({"query": q}).encode())
        bad = [e for e in j.get("errors", []) if e.get("type") != "NOT_FOUND"]
        if bad or not j.get("data"): raise RuntimeError(f"GraphQL: {bad or j}")
        out |= {r: j["data"][f"r{n}"] for n, r in enumerate(batch)}
    return out

def is_candidate(i, listed):
    """Worth looking for a .fwsc in: on an FM-1 list or names the device, is not a tool, and is not an untouched copy."""
    text = " ".join([i["nameWithOwner"], i["description"] or "", *(t["topic"]["name"] for t in i["repositoryTopics"]["nodes"])])
    about = i["nameWithOwner"].split("/")[1].replace("-", " ").replace("_", " ") + " . " + (i["description"] or "")
    if not (listed or DEVICE.search(text)) or (TOOL.search(about) and not FIRMWARE.search(about)): return False
    if OTHER.search(text) and not re.search(r"fm[-_ ]?1(?!\d)", text, re.I): return False
    p = i["parent"]
    if not p: return True
    renamed = i["nameWithOwner"].split("/")[1].lower() != p["nameWithOwner"].split("/")[1].lower()
    return i["pushedAt"] > i["createdAt"] and (renamed or (i["description"] or "") != (p["description"] or ""))

def find_fwsc(i, cache):
    """(release tag, file name) of the newest .fwsc, or None. Releases first, then the files of the repo."""
    for r in i["releases"]["nodes"]:
        for a in r["releaseAssets"]["nodes"]:
            if a["name"].lower().endswith(".fwsc") and not r["isDraft"]: return r["tagName"], a["name"]
    if not i["defaultBranchRef"]: return None
    name, head = i["nameWithOwner"], i["defaultBranchRef"]["target"]["oid"]
    if cache.get(name, [None])[0] != head:
        tree = api(f"repos/{name}/git/trees/{head}?recursive=1")["tree"]
        cache[name] = [head, next((t["path"] for t in tree if t["path"].lower().endswith(".fwsc")), None)]
    return ("", cache[name][1]) if cache[name][1] else None

def load(name, default):
    p = root/"data"/name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

def save(name, head, key, rows):  # one row per line keeps the daily diff readable
    o, c = ("{", "}") if isinstance(rows, dict) else ("[", "]")
    lines = [f"{json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}" for k, v in rows.items()] if o == "{" else [json.dumps(v, ensure_ascii=False) for v in rows]
    (root/"data"/name).write_text("{" + "".join(f"{json.dumps(k)}: {json.dumps(v)},\n" for k, v in head.items())
                                  + f"{json.dumps(key)}: {o}\n" + ",\n".join(lines) + f"\n{c}}}\n", encoding="utf-8", newline="\n")

def main():
    curated = []
    for d in load("firmwares.json", []):
        m = re.match(r"https://github\.com/([^/]+/[^/#?]+)", d.get("repo", ""))
        if m and m[1] not in curated: curated.append(m[1])
    repos = {r.lower(): r for r in curated + [f["repo"] for f in load("releases.json", {"firmwares": []})["firmwares"]]}
    listed = set()  # many of these have no description to go by
    for url in LISTS:
        try: text = fetch(url)
        except OSError as e: print(f"skipped {url}: {e}"); continue
        for r in re.findall(r"https://github\.com/([\w.-]+/[\w.-]+)", text):
            r = r.rstrip(".").removesuffix(".git"); repos.setdefault(r.lower(), r); listed.add(r.lower())
        print(f"{len(repos):5d} repos after {url.split('/')[4]}", flush=True)
    for q in SEARCHES:
        for j in search(q, dt.date.fromisoformat(SINCE), dt.date.today()):
            if DEVICE.search(" ".join([j["full_name"], j["description"] or "", *j["topics"]])): repos.setdefault(j["full_name"].lower(), j["full_name"])
        print(f"{len(repos):5d} repos after search '{q}'", flush=True)

    info = metadata(list(repos.values()))
    meta = {}
    for r in curated:
        i = info[r]
        meta[r] = {"error": 404} if not i else {"pushed_at": i["pushedAt"][:10], "stargazers_count": i["stargazerCount"], "archived": i["isArchived"],
                   "license": (i["licenseInfo"] or {}).get("spdxId"), "fork_of": (i["parent"] or {}).get("nameWithOwner"), "description": i["description"]}
    unique = {i["nameWithOwner"]: i for i in info.values() if i}  # a renamed repo can show up twice
    ours = {info[r]["nameWithOwner"] for r in curated if info[r]}
    todo = [i for n, i in unique.items() if n in ours or (i["createdAt"] >= SINCE and is_candidate(i, n.lower() in listed))]
    print(f"{len(unique)} repos exist, checking {len(todo)} for a .fwsc file", flush=True)

    old = load("fwsc-cache.json", {"repos": {}})["repos"]
    cache = {i["nameWithOwner"]: old[i["nameWithOwner"]] for i in todo if i["nameWithOwner"] in old}
    def probe(i):
        try: return find_fwsc(i, cache)
        except urllib.error.HTTPError as e:
            if e.code in (404, 409, 451): return None  # emptied or taken down since the query
            raise
    with concurrent.futures.ThreadPoolExecutor(6) as pool: hits = list(pool.map(probe, todo))
    rows = [{"repo": i["nameWithOwner"], "description": " ".join((i["description"] or "").split()), "stars": i["stargazerCount"],
             "created": i["createdAt"], "pushed": i["pushedAt"], "license": (i["licenseInfo"] or {}).get("spdxId"),
             "fork_of": (i["parent"] or {}).get("nameWithOwner"), "version": hit[0], "fwsc": hit[1]}
            for i, hit in zip(todo, hits) if hit]
    if not rows: sys.exit("no firmware found at all, refusing to overwrite the list")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save("github-meta.json", {"fetched": now}, "repos", meta)
    save("releases.json", {"fetched": now}, "firmwares", sorted(rows, key=lambda r: r["repo"].lower()))
    save("fwsc-cache.json", {}, "repos", dict(sorted(cache.items())))
    print(f"{len(rows)} firmwares with a .fwsc file")

if __name__ == "__main__": main()
