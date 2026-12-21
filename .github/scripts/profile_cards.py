"""Manual refresh of the three zVISCERAL profile cards. Python 3.11+, stdlib only."""
import collections
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
import urllib.parse
import time
import xml.etree.ElementTree as ET

OWNER = "zVISCERAL"
OUTPUT = Path("profile-summary-card-output/github_dark")
CARDS = ("0-profile-details.svg", "3-stats.svg", "1-repos-per-language.svg")
NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", NS)


def github(token, path, body=None):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "X-GitHub-Api-Version": "2026-03-10", "Accept": "application/vnd.github+json",
                 "User-Agent": "zVISCERAL-profile-cards"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in (502, 503, 504) or attempt == 2:
                raise
            time.sleep(2 ** attempt)


def repository_totals(token, query, today):
    """Some fine-grained tokens see private history but return an empty calendar.

    Start with the owner's verified GitHub totals just before the UTC cutoff.
    Recompute everything since the boundary on every click, independently of
    the current SVGs. Only counts leave the runner.
    """
    base = json.loads(Path(__file__).with_name("activity-baseline.json").read_text())
    start = base["before"]
    stop = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    additions = collections.Counter()
    commits = 0
    saw_private = False
    seen = set()
    profile_repo = github(token, f"/repos/{OWNER}/{OWNER}")
    for page in range(1, 101):
        repos = github(token, "/user/repos?affiliation=owner&per_page=100&page=" + str(page))
        # Fine-grained listings may omit the public profile repository.
        for repo in ([profile_repo] if page == 1 else []) + repos:
            if repo["fork"] or repo["id"] in seen or repo["owner"]["login"].casefold() != OWNER.casefold():
                continue
            seen.add(repo["id"])
            saw_private |= repo["private"]
            if start <= repo["created_at"] <= stop:
                additions[repo["created_at"][:7]] += 1
            if (repo["pushed_at"] or "") < start:
                continue
            # The commits endpoint defaults to the default branch. The owner
            # filter excludes GitHub Actions' own profile update commits.
            path = f"/repos/{OWNER}/" + urllib.parse.quote(repo["name"], safe="") + "/commits?"
            for batch in range(1, 1001):
                params = urllib.parse.urlencode(dict(author=OWNER, since=start, until=stop,
                                                     per_page=100, page=batch))
                try:
                    items = github(token, path + params)
                except urllib.error.HTTPError as error:
                    if error.code == 409 and repo["size"] == 0:
                        break
                    raise RuntimeError(f"Unable to read complete commit history (HTTP {error.code}).") from None
                for item in items:
                    date = item["commit"]["author"]["date"]
                    if start <= date <= stop:
                        additions[date[:7]] += 1
                        commits += 1
                if len(items) < 100:
                    break
            else:
                raise RuntimeError("Commit pagination limit reached.")
        if len(repos) < 100:
            break
    else:
        raise RuntimeError("Repository pagination limit reached.")
    if not saw_private:
        stop_for_token("The profile token cannot read the expected private commit history")

    # PR and issue data may require separate permissions. Retain the verified
    # historical totals even if the token only sees recent public activity.
    counts = {}
    for kind in ("pullRequests", "issues"):
        counts[kind] = base[kind]
        cursor = None
        while True:
            result = query(kind + """(first:100, after:$cursor, orderBy:{field:CREATED_AT,direction:DESC}){
                nodes { createdAt } pageInfo { endCursor hasNextPage }
            }""", "($cursor:String)", {"cursor": cursor})[kind]
            for node in result["nodes"]:
                date = node["createdAt"]
                if start <= date <= stop:
                    additions[date[:7]] += 1
                    counts[kind] += 1
            if not result["pageInfo"]["hasNextPage"] or any(n["createdAt"] < start for n in result["nodes"]):
                break
            cursor = result["pageInfo"]["endCursor"]

    months = collections.Counter(base["months"])
    months.update(additions)
    end_index = today.year * 12 + today.month - 1
    window = {}
    for index in range(end_index - 12, end_index + 1):
        year, month = divmod(index, 12)
        key = f"{year:04d}-{month + 1:02d}"
        window[key] = months[key]
    return (base["contributions"] + sum(additions.values()), base["commits"] + commits,
            window, counts["pullRequests"], counts["issues"], base["languageNames"])


def collect(token, minimum=0):
    def query(fields, variables="", values=None):
        response = github(token, "/graphql", {
            "query": "query" + variables + " { viewer { login " + fields + " } }",
            "variables": values or {}
        })
        if response.get("errors") or not response.get("data"):
            raise RuntimeError("GitHub did not return complete contribution data.")
        viewer = response["data"]["viewer"]
        if viewer["login"].casefold() != OWNER.casefold():
            raise RuntimeError("The GitHub sign-in does not belong to this profile.")
        return viewer

    profile = query("""
        createdAt
        contributionsCollection {
            contributionCalendar { totalContributions weeks { contributionDays { date contributionCount } } }
        }
        repositoriesContributedTo(first:1, includeUserRepositories:true, privacy:PUBLIC,
          contributionTypes:[COMMIT, ISSUE, PULL_REQUEST, REPOSITORY]) { totalCount }
        pullRequests(first:1) { totalCount }
        issues(first:1) { totalCount }
    """)
    calendar = profile["contributionsCollection"]["contributionCalendar"]
    months = collections.Counter()
    for week in calendar["weeks"]:
        for day in week["contributionDays"]:
            months[day["date"][:7]] += day["contributionCount"]
    if sum(months.values()) != calendar["totalContributions"]:
        raise RuntimeError("Incomplete contribution calendar.")

    joined = dt.date.fromisoformat(profile["createdAt"][:10])
    today = dt.datetime.now(dt.timezone.utc).date()
    years = range(joined.year, today.year + 1)
    totals = query(" ".join(
        f'y{y}: contributionsCollection(from:"{y}-01-01T00:00:00Z",to:"{y}-12-31T23:59:59Z")'
        '{ totalCommitContributions contributionCalendar { totalContributions } }' for y in years
    ))
    contributions = sum(totals[f"y{y}"]["contributionCalendar"]["totalContributions"] for y in years)
    commits = sum(totals[f"y{y}"]["totalCommitContributions"] for y in years)

    prs, issues = profile["pullRequests"]["totalCount"], profile["issues"]["totalCount"]
    fallback = not commits or not calendar["totalContributions"] or contributions < minimum
    expected_languages = []
    if fallback:
        contributions, commits, months, prs, issues, expected_languages = repository_totals(token, query, today)

    # Read language counts separately, with no repository identifiers in the output.
    langs, colors = collections.Counter(), {}
    public = stars = private = 0
    after = None
    while True:
        page = query("""
            repositories(isFork:false,first:100,after:$after,ownerAffiliations:OWNER) {
              nodes { visibility stargazerCount primaryLanguage { name color } }
              pageInfo { hasNextPage endCursor }
            }
        """, "($after:String)", {"after": after})["repositories"]
        for repo in page["nodes"]:
            if repo["visibility"] == "PUBLIC":
                public += 1
                stars += repo["stargazerCount"]
            if repo["visibility"] == "PRIVATE":
                private += 1
            lang = repo["primaryLanguage"]
            if lang:
                langs[lang["name"]] += 1
                colors[lang["name"]] = lang["color"] or "#586e75"
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]

    # Only the visible top five percentages are needed, not private repository counts.
    # A token scoped to a subset of repositories can miss entire languages.
    top = langs.most_common(5) if private and all(name in langs for name in expected_languages) else []
    scale = sum(count for _, count in top)
    return {
        "contributions": contributions,
        "public": public,
        "years": today.year - joined.year - ((today.month, today.day) < (joined.month, joined.day)),
        "months": sorted(months.items()),
        "stats": [stars, commits, prs, issues, profile["repositoriesContributedTo"]["totalCount"]],
        "fallback": fallback,
        "languages": [(name, colors[name], round(count / scale, 6)) for name, count in top],
    }


def validate(data):
    months, stats, langs = data["months"], data["stats"], data["languages"]
    counts = [data["contributions"], data["public"], data["years"], *stats, *(n for _, n in months)]
    if not all(type(n) is int and 0 <= n < 100000000 for n in counts):
        raise RuntimeError("Invalid count.")
    if len(stats) != 5 or not stats[1] or data["contributions"] < stats[1]:
        raise RuntimeError("Missing or incomplete lifetime activity. Keeping the last published cards.")
    if len(months) not in (12, 13) or sum(n for _, n in months) > data["contributions"]:
        raise RuntimeError("Unexpected calendar length or total.")
    dates = [dt.date.fromisoformat(m + "-01") for m, n in months]
    indices = [d.year * 12 + d.month for d in dates]
    if any(b != a + 1 for a, b in zip(indices, indices[1:])):
        raise RuntimeError("Incomplete calendar.")
    if not langs:
        return
    if not 1 <= len(langs) <= 5 or abs(sum(x[2] for x in langs) - 1) > 0.00001:
        raise RuntimeError("Missing language data.")
    for name, color, fraction in langs:
        if not (0 < fraction <= 1 and re.fullmatch(r"#[a-fA-F0-9]{6}", color)
                and 0 < len(name) <= 48 and name.isprintable()):
            raise RuntimeError("Invalid language data.")


def svg(tag, **attrs):
    return ET.Element("{" + NS + "}" + tag, {k: str(v) for k, v in attrs.items()})


def graph(panel, months):
    # Keep the existing card layout, using a monotone cubic curve between monthly totals.
    dates = [dt.date.fromisoformat(m + "-01") for m, _ in months]
    xs = [380 * (date - dates[0]).days / (dates[-1] - dates[0]).days for date in dates]
    peak = max(1, max(value for _, value in months))
    step = next(s * 10**i for i in range(9) for s in (1, 2, 5) if s * 10**i * 10 >= peak)
    high = math.ceil(peak / step) * step
    ys = [110 * (1 - value / high) for _, value in months]
    slopes = [(ys[i+1] - ys[i]) / (xs[i+1] - xs[i]) for i in range(len(xs)-1)]
    tangents = [slopes[0]]
    for a, b in zip(slopes, slopes[1:]):
        tangents.append(2*a*b/(a+b) if a*b > 0 else 0)
    tangents.append(slopes[-1])
    path = f"M0,{ys[0]:.3f}"
    for i, x in enumerate(xs[1:]):
        dx = (x - xs[i]) / 3
        path += (f"C{xs[i]+dx:.3f},{ys[i]+tangents[i]*dx:.3f} "
                 f"{x-dx:.3f},{ys[i+1]-tangents[i+1]*dx:.3f} {x:.3f},{ys[i+1]:.3f}")
    panel.find(".//{*}g[@class='gpsc-chart']/{*}path").set("d", path + "L380,110H0Z")
    for axis, ticks, horizontal in (
        (panel.find("./{*}g[@transform='translate(-30,110)']"),
         [(x, date.strftime("%y/%m")) for x, date in zip(xs[::2], dates[::2])], True),
        (panel.find("./{*}g[@transform='translate(350,0)']"),
         [(110 * (1 - i/high), str(i)) for i in range(0, high+1, step)], False),
    ):
        for previous in axis.findall("./{*}g"):
            axis.remove(previous)
        for pos, value in ticks:
            coords = f"{pos+0.5:.3f},0" if horizontal else f"0,{pos+0.5:.3f}"
            tick = svg("g", transform=f"translate({coords})")
            tick.append(svg("line", stroke="currentColor", **({"y2":6} if horizontal else {"x2":6})))
            label = svg("text", fill="currentColor", **({"y":9, "dy":"0.71em"} if horizontal
                                                       else {"x":9, "dy":"0.32em"}))
            label.text = value
            tick.append(label)
            axis.append(tick)


def donut(panel, languages):
    legend, chart = panel
    del legend[:]
    del chart[:]
    angle = -math.pi / 2
    for i, (name, color, fraction) in enumerate(languages):
        legend.append(svg("rect", y=f"{18 + 25.2*i:.1f}", width=14, height=14,
                          fill=color, stroke="#0d1117"))
        label = svg("text", x="16.8", y=f"{30 + 25.2*i:.1f}", fill="#c9d1d9",
                    style=f"font-size: {min(14, 172/len(name)):.1f}px")
        label.text = name
        legend.append(label)
        if len(languages) == 1:
            chart.append(svg("circle", cx=0, cy=0, r=47.5, stroke=color, fill="none",
                             **{"stroke-width":25}))
            continue
        def point(r, theta):
            return f"{r*math.cos(theta):.4f},{r*math.sin(theta):.4f}"
        end = angle + math.tau * fraction / sum(item[2] for item in languages)
        large = int(end - angle > math.pi)
        curve = (f"M{point(60,angle)}A60,60 0 {large} 1 {point(60,end)}"
                 f"L{point(35,end)}A35,35 0 {large} 0 {point(35,angle)}Z")
        chart.append(svg("path", d=curve, fill=color, stroke="#0d1117", style="stroke-width:2px"))
        angle = end


def render(data, sources):
    validate(data)
    roots = [ET.fromstring(source) for source in sources]
    details, stats, languages = [root.find("./{*}g/{*}g") for root in roots]
    left, right = details
    title, repos, joined = left.findall("./{*}text")
    title.text = f"{data['contributions']:,} Contributions on GitHub"
    repos.text = f"{data['public']} Public Repo" + ("" if data["public"] == 1 else "s")
    joined.text = f"Joined GitHub {data['years']} years ago"
    graph(right, data["months"])
    caption = right.find("./{*}g/{*}text[@x='230']")
    caption.text = "monthly contributions" if data["fallback"] else "contributions in the last year"
    numbers = stats.findall(".//{*}text[@x='130']")
    # A contribution-only credential can lack private repository access.
    # In that case preserve the last private-inclusive PR, issue and language data.
    for i, (label, number) in enumerate(zip(numbers, data["stats"], strict=True)):
        if data["fallback"] and i in (2, 3, 4):
            number = max(number, int(label.text.replace(",", "")))
        if data["languages"] or i not in (2, 3) or data["fallback"]:
            label.text = f"{number:,}"
    if data["languages"]:
        donut(languages, data["languages"])
    output = [ET.tostring(root, encoding="unicode") + "\n" for root in roots]
    if not data["languages"]:
        output[2] = sources[2]
    for content in output:
        if ET.fromstring(content).tag != "{" + NS + "}svg":
            raise RuntimeError("The chart is not SVG.")
    return output


def report(message):
    print(message)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write(message + "\n\n")


def stop_for_token(reason):
    report(f"### {reason}\n\nThe published cards have been left unchanged.")
    report("1. Check the [fine-grained profile token](https://github.com/settings/personal-access-tokens). "
           "It needs read access to repository contents for commit history.")
    report("2. [Update SUMMARY_GITHUB_TOKEN]"
           "(https://github.com/zVISCERAL/zVISCERAL/settings/secrets/actions/SUMMARY_GITHUB_TOKEN) "
           "with the new value. Keep the token in Actions secrets.")
    report("3. [Run Update profile cards again]"
           "(https://github.com/zVISCERAL/zVISCERAL/actions/workflows/update-profile-cards.yml) on main.")
    raise SystemExit("::error::" + reason + " See the run summary for instructions.")


def main():
    token = os.environ.get("PROFILE_TOKEN", "").strip()
    if not token:
        stop_for_token("The profile token is missing")
    try:
        files = [OUTPUT / name for name in CARDS]
        sources = [path.read_text(encoding="utf-8") for path in files]
        old = ET.fromstring(sources[0]).findall(".//{*}text")[1].text
        previous = int(old.split()[0].replace(",", ""))
        data = collect(token, previous)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            stop_for_token("GitHub rejected SUMMARY_GITHUB_TOKEN")
        raise
    if data["fallback"]:
        report(f'Reconstructed {data["contributions"]:,} contributions and {data["stats"][1]:,} commits from repository activity.')
    # Never overwrite good totals when a token loses visibility.
    previous_commits = int(ET.fromstring(sources[1]).findall(".//{*}text[@x='130']")[1].text.replace(",", ""))
    if data["stats"][1] < previous_commits or data["contributions"] < previous:
        stop_for_token("GitHub returned incomplete activity. Check private contribution access")
    results = render(data, sources)
    for path, content in zip(files, results):
        if path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
    report(f'### {data["contributions"]:,} contributions and {data["stats"][1]:,} commits')
    if data["fallback"]:
        report("The contribution API returned incomplete data. Totals use the verified December 21, 2026 "
               "snapshot plus authored default-branch commits in accessible owned non-forks, new repositories, "
               "visible PRs and issues since then. Reviews, changes in repository access and contributions "
               "to other owners' repositories may differ from GitHub's calendar.")
    if not data["languages"]:
        report("The token sees limited repository metadata. The last verified language chart was preserved.")
    report("[View profile](https://github.com/zVISCERAL)")


if __name__ == "__main__":
    main()
