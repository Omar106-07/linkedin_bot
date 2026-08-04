"""LinkedIn job alert bot.

Uses LinkedIn's public "guest" job search endpoint (the same one that backs
linkedin.com/jobs/search for logged-out visitors), so no LinkedIn account or
credentials are needed. This is lower-risk than logging in and automating a
real account, but LinkedIn can still rate-limit or change this endpoint
without notice — if results stop coming back, check the HTTP status printed
in the console.

Run directly (`python linkedin_bot.py`) to start polling. Once running, type
--help into the same terminal for the full list of live parameters.
"""
import re
import sys
import threading
import time

import requests
from bs4 import BeautifulSoup

from common.config import load_config, print_help
from common.keywords import matches
from common.notifier import send_job_alert
from common.storage import is_new, mark_seen

# --------------------------------------------------------------------------
# Configuration & constants
# --------------------------------------------------------------------------

SOURCE = "LinkedIn"
GUEST_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
RESULTS_PER_PAGE = 25
JOB_ID_RE = re.compile(r"jobPosting:(\d+)")
EGYPT_LOCATIONS_RE = re.compile(
    r"\b(egypt|cairo|alexandria|giza|mansoura|luxor|aswan|suez|port said|sharm el sheikh)\b"
)
RECENT_POSTED_RE = re.compile(r"\b(\d+\s*(hour|hours|day|days|week|weeks))\b")


# --------------------------------------------------------------------------
# Scraping: fetch job cards and pull structured data out of the raw HTML
# --------------------------------------------------------------------------

def _extract_metadata(card) -> dict:
    """Pull experience/posted-time/workplace/employment hints out of a card's metadata text."""
    metadata_text = []
    for selector in [
        "span.job-search-card__location",
        "span.job-search-card__metadata-wrapper",
        "div.job-search-card__metadata-wrapper",
        "ul.job-search-card__metadata-list",
    ]:
        el = card.select_one(selector)
        if el:
            metadata_text.append(el.get_text(" ", strip=True))

    metadata_text = " ".join(metadata_text)
    lines = [line.strip() for line in metadata_text.splitlines() if line.strip()]
    lower_text = " ".join(lines).lower()

    workplace_type = ""
    if "remote" in lower_text:
        workplace_type = "Remote"
    elif "hybrid" in lower_text:
        workplace_type = "Hybrid"
    elif "on-site" in lower_text or "onsite" in lower_text:
        workplace_type = "On-site"

    employment_type = ""
    if "full-time" in lower_text or "full time" in lower_text:
        employment_type = "Full-time"
    elif "part-time" in lower_text or "part time" in lower_text:
        employment_type = "Part-time"

    experience = ""
    experience_match = re.search(
        r"(entry level|associate|mid[- ]senior|senior|director|\d+\s*(year|years|yr|yrs|month|months))",
        lower_text,
        re.I,
    )
    if experience_match:
        experience = experience_match.group(0)

    posted_time = ""
    posted_match = re.search(r"(\d+\s*(hour|hours|day|days|week|weeks|month|months))", lower_text, re.I)
    if posted_match:
        posted_time = posted_match.group(0)

    return {
        "experience": experience.title() if experience else "n/a",
        "posted_time": posted_time if posted_time else "n/a",
        "workplace_type": workplace_type or "unknown",
        "employment_type": employment_type or "unknown",
    }


def fetch_jobs(search_term: str, location: str, results_per_search: int) -> list[dict]:
    """Fetch and parse every job card for one search term, paginating until results_per_search is covered."""
    jobs = []
    for start in range(0, results_per_search, RESULTS_PER_PAGE):
        params = {"keywords": search_term, "location": location, "start": start}
        resp = requests.get(GUEST_SEARCH_URL, params=params, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            print(f"[linkedin] HTTP {resp.status_code} for '{search_term}' (start={start}), stopping this term.")
            break
        if not resp.text.strip():
            break  # no more results

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select("li div.base-card")
        if not cards:
            break

        for card in cards:
            urn = card.get("data-entity-urn", "")
            m = JOB_ID_RE.search(urn)
            job_id = m.group(1) if m else None

            title_el = card.select_one("h3.base-search-card__title")
            company_el = card.select_one("h4.base-search-card__subtitle")
            location_el = card.select_one("span.job-search-card__location")
            link_el = card.select_one("a.base-card__full-link")

            if not job_id or not title_el or not link_el:
                continue

            metadata = _extract_metadata(card)
            jobs.append(
                {
                    "job_id": job_id,
                    "title": title_el.get_text(strip=True),
                    "company": company_el.get_text(strip=True) if company_el else "",
                    "location": location_el.get_text(strip=True) if location_el else "",
                    "url": link_el["href"].split("?")[0],
                    "experience": metadata["experience"],
                    "posted_time": metadata["posted_time"],
                    "workplace_type": metadata["workplace_type"],
                    "employment_type": metadata["employment_type"],
                }
            )

        time.sleep(1)  # be polite between pages

    return jobs


# --------------------------------------------------------------------------
# Filtering: runtime filters (--posted-max-days / --workplace / --employment
# / --experience) applied on top of the include/exclude keyword match
# --------------------------------------------------------------------------

def _parse_posted_days(posted_time: str | None) -> int | None:
    if not posted_time:
        return None
    text = posted_time.lower()
    if "hour" in text:
        return 0
    if "day" in text:
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else 0
    if "week" in text:
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) * 7 if match else 7
    if "month" in text:
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) * 30 if match else 30
    return None


def _matches_runtime_filters(job: dict, runtime_filters: dict) -> bool:
    if not runtime_filters:
        return True

    if "posted_max_days" in runtime_filters:
        posted_days = _parse_posted_days(job.get("posted_time"))
        if posted_days is not None and posted_days > runtime_filters["posted_max_days"]:
            return False

    workplace = runtime_filters.get("workplace")
    if workplace and workplace != "any":
        workplace_value = (job.get("workplace_type") or "unknown").lower()
        if workplace_value != workplace.lower():
            return False

    employment = runtime_filters.get("employment")
    if employment and employment != "any":
        employment_value = (job.get("employment_type") or "unknown").lower()
        if employment_value != employment.lower():
            return False

    experience = runtime_filters.get("experience")
    if experience and experience != "any":
        exp_value = (job.get("experience") or "n/a").lower()
        if experience == "entry" and "entry" not in exp_value:
            return False
        if experience == "associate" and "associate" not in exp_value:
            return False
        if experience == "mid-senior" and "mid" not in exp_value and "senior" not in exp_value:
            return False
        if experience == "senior" and "senior" not in exp_value:
            return False
        if experience == "director" and "director" not in exp_value:
            return False

    return True


def _is_egypt_location(job: dict) -> bool:
    """Hard requirement: the job's own displayed location must actually mention Egypt.

    LinkedIn's guest search endpoint doesn't really filter by location text like
    "Remote" — it silently falls back to returning globally scattered jobs (Canada,
    Latvia, China, etc.) instead of erroring. Sorting Egypt-first isn't enough to
    stop those from appearing, so this filters them out entirely regardless of
    which search (--country/--state or a location in extra_locations) found them.
    """
    return bool(EGYPT_LOCATIONS_RE.search((job.get("location") or "").lower()))


# --------------------------------------------------------------------------
# Ranking: push Egypt-located / remote / recently-posted jobs to the top
# --------------------------------------------------------------------------

def _job_priority(job: dict) -> tuple[int, int, int, str]:
    haystack = " ".join(
        [
            job.get("title", ""),
            job.get("company", ""),
            job.get("location", ""),
            job.get("workplace_type", ""),
            job.get("experience", ""),
            job.get("posted_time", ""),
        ]
    ).lower()
    egypt_score = 1 if EGYPT_LOCATIONS_RE.search(haystack) else 0
    remote_score = 1 if "remote" in haystack or "hybrid" in haystack else 0
    recent_score = 1 if RECENT_POSTED_RE.search(haystack) else 0
    return (1 - egypt_score, 1 - remote_score, 1 - recent_score, job.get("title", ""))


# --------------------------------------------------------------------------
# Main run loop
# --------------------------------------------------------------------------

def run_once(config: dict) -> None:
    li_cfg = config["linkedin"]
    runtime_filters = config.get("runtime_filters", {})
    new_matches = []

    # Always search the configured primary location (e.g. "Remote") plus any
    # extra locations (e.g. "Egypt") so Egypt/Cairo-based postings that aren't
    # tagged remote still get pulled in, on top of the Egypt-first sort below.
    locations = [li_cfg["location"]] + [
        loc for loc in li_cfg.get("extra_locations", []) if loc != li_cfg["location"]
    ]

    for term in li_cfg["search_terms"]:
        for location in locations:
            print(f"[linkedin] Searching '{term}' in '{location}'...")
            jobs = fetch_jobs(term, location, li_cfg.get("results_per_search", RESULTS_PER_PAGE))
            jobs = sorted(jobs, key=_job_priority)

            for job in jobs:
                if not _is_egypt_location(job):
                    continue
                if not matches(job["title"], config["include_keywords"], config.get("exclude_keywords")):
                    continue
                if not _matches_runtime_filters(job, runtime_filters):
                    continue
                if not is_new(SOURCE, job["job_id"]):
                    continue

                mark_seen(
                    SOURCE,
                    job["job_id"],
                    job["title"],
                    job["company"],
                    job["location"],
                    job["url"],
                    experience=job.get("experience"),
                    posted_time=job.get("posted_time"),
                    workplace_type=job.get("workplace_type"),
                )
                new_matches.append(job)

    if new_matches:
        print(f"[linkedin] {len(new_matches)} new matching job(s) found.")
        send_job_alert(SOURCE, new_matches)
    else:
        print("[linkedin] No new matches this pass.")


# --------------------------------------------------------------------------
# Live terminal parameters: a background thread that lets you type flags
# into the running bot's terminal and have them applied without restarting
# --------------------------------------------------------------------------

def _watch_terminal_commands(config: dict) -> None:
    if not sys.stdin.isatty():
        return

    print(
        "\n[linkedin] Ready for live parameters. Type --help for the list, "
        "or a line of flags (e.g. --location Cairo) and press Enter.\n"
        "[linkedin] Press Enter with nothing typed to keep current settings.\n"
    )

    while True:
        print("linkedin-params> ", end="", flush=True)
        try:
            line = sys.stdin.readline()
        except Exception:
            break
        if not line:
            break

        command = line.strip()
        if not command:
            continue

        if command in {"--help", "help"}:
            print_help("linkedin")
            continue

        if command.startswith("--"):
            try:
                parsed = load_config(command.split(), exit_on_help=False, bot="linkedin")
            except SystemExit:
                continue
            config.clear()
            config.update(parsed)
            print("[linkedin] Updated settings from terminal input.")
        else:
            print(f"[linkedin] Unrecognized input '{command}'. Type --help for the option list.")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main() -> None:
    config = load_config(bot="linkedin")
    poll_minutes = config["linkedin"]["poll_interval_minutes"]

    command_thread = threading.Thread(target=_watch_terminal_commands, args=(config,), daemon=True)
    command_thread.start()

    while True:
        try:
            run_once(config)
        except Exception as exc:  # keep the loop alive across transient errors
            print(f"[linkedin] Error during run: {exc}")

        print(f"[linkedin] Sleeping {poll_minutes} minute(s)...\n")
        time.sleep(poll_minutes * 60)


if __name__ == "__main__":
    main()
