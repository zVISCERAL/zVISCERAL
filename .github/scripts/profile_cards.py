"""Manual refresh of the three zVISCERAL profile cards. Python 3.11+, stdlib only."""
import collections
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

OWNER = "zVISCERAL"
REPO = f"{OWNER}/{OWNER}"
ACTIONS = f"/repos/{REPO}/actions"
WORKFLOW = "update-profile-cards.yml"
OUTPUT = Path("profile-summary-card-output/github_dark")
CARDS = ("0-profile-details.svg", "3-stats.svg", "1-repos-per-language.svg")
NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", NS)


def local_sign_in():
    # Keep the existing GitHub sign-in on this machine. Never send it to the runner.
    gcm = Path(os.environ["ProgramFiles"]) / "Git/mingw64/bin/git-credential-manager.exe"
    result = subprocess.run(
        [str(gcm), "get"], text=True, capture_output=True, timeout=30,
        input=f"protocol=https\nhost=github.com\nusername={OWNER}\n\n",
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
    )
    for line in result.stdout.splitlines():
        if line.startswith("password=") and result.returncode == 0:
            return line.partition("=")[2]
    raise RuntimeError("Sign in to Git for Windows as zVISCERAL and try again.")


def github(token, path, body=None):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "X-GitHub-Api-Version": "2026-03-10", "Accept": "application/vnd.github+json",
                 "User-Agent": "zVISCERAL-profile-cards"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def collect(token):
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

    # GitHub supplies language information directly. No project names or file contents needed.
    langs, colors = collections.Counter(), {}
    public = stars = 0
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
            lang = repo["primaryLanguage"]
            if lang:
                langs[lang["name"]] += 1
                colors[lang["name"]] = lang["color"] or "#586e75"
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]

    # Only the visible top five percentages are needed, not private repository counts.
    top = langs.most_common(5)
    scale = sum(count for _, count in top)
    return {
        "contributions": contributions,
        "public": public,
        "years": today.year - joined.year - ((today.month, today.day) < (joined.month, joined.day)),
        "months": sorted(months.items()),
        "stats": [stars, commits, profile["pullRequests"]["totalCount"],
                  profile["issues"]["totalCount"], profile["repositoriesContributedTo"]["totalCount"]],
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
    numbers = stats.findall(".//{*}text[@x='130']")
    for label, number in zip(numbers, data["stats"], strict=True):
        label.text = f"{number:,}"
    donut(languages, data["languages"])
    output = [ET.tostring(root, encoding="unicode") + "\n" for root in roots]
    for content in output:
        if ET.fromstring(content).tag != "{" + NS + "}svg":
            raise RuntimeError("The chart is not SVG.")
    return output


def runner():
    payload = os.getenv("PROFILE_SUMMARY")
    if payload:
        data = json.loads(payload)
    else:
        token = os.environ.get("PROFILE_TOKEN")
        if not token:
            raise RuntimeError("Use the desktop updater or configure SUMMARY_GITHUB_TOKEN.")
        try:
            data = collect(token)
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise RuntimeError("Use the desktop updater. GitHub rejected SUMMARY_GITHUB_TOKEN.") from None
            raise
    files = [OUTPUT / name for name in CARDS]
    results = render(data, [path.read_text(encoding="utf-8") for path in files])
    for path, content in zip(files, results):
        path.write_text(content, encoding="utf-8")
    print("Validated the profile, statistics and language cards.")


def desktop(preview):
    print("Reading your GitHub activity...", flush=True)
    token = local_sign_in()
    data = collect(token)
    validate(data)
    print(f"{data['contributions']:,} contributions   |   {data['stats'][1]:,} commits")
    print("Sending the chart totals to GitHub Actions...", flush=True)
    response = github(token, f"{ACTIONS}/workflows/{WORKFLOW}/dispatches", {
        "ref": "main",
        "inputs": {"summary": json.dumps(data, separators=(",", ":")),
                   "preview": "true" if preview else "false"},
    })
    run_id = int(response["workflow_run_id"])
    print(f"https://github.com/{REPO}/actions/runs/{run_id}", flush=True)
    for _ in range(60):
        time.sleep(3)
        run = github(token, f"{ACTIONS}/runs/{run_id}")
        if run["status"] == "completed":
            if run["conclusion"] != "success":
                raise RuntimeError("The refresh did not succeed. See the run above.")
            if preview:
                print("Verified all three cards without publishing.")
            else:
                print(f"Your cards are up to date.  https://github.com/{OWNER}")
            return
    print("The job is still running. Check the link above for the result.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--render"]:
        runner()
    elif sys.argv[1:] in (["--manual"], ["--preview"]):
        try:
            desktop("--preview" in sys.argv)
        except (RuntimeError, urllib.error.URLError, OSError, subprocess.SubprocessError) as error:
            print("Refresh failed:", error)
            sys.exit(1)
        finally:
            if "--manual" in sys.argv and sys.stdin.isatty():
                input("\nPress Enter to close.")
    else:
        sys.exit("Use --manual to refresh your GitHub activity or --preview to test.")
