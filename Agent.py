"""
╔══════════════════════════════════════════════════════════════════╗
║           MEETING INTELLIGENCE PIPELINE v2.0                    ║
║  Chains: Email Summarizer → Calendar Conflict Resolver →         ║
║          Meeting Agenda Agent (with owner assignment,            ║
║          pre-read tasks & follow-up task list)                   ║
╚══════════════════════════════════════════════════════════════════╝
"""

import csv
import json
import os
import sys
from datetime import datetime, date
from typing import List, Optional
from pydantic import BaseModel
from openai import OpenAI

# ─── CONFIG ──────────────────────────────────────────────────────
BUFFER_MINUTES       = 10         # min gap between calendar events
EMAIL_INPUT_PATH     = "email.txt"
CALENDAR_INPUT_PATH  = "calendar.csv"
MEETING_INPUT_PATH   = "meeting.txt"
OUTPUT_DIR           = "output"
MODEL                = "gpt-4o-mini"
# ─────────────────────────────────────────────────────────────────

client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))
os.makedirs(OUTPUT_DIR, exist_ok=True)


# ══════════════════════════════════════════════════════════════════
#  PYDANTIC SCHEMAS
# ══════════════════════════════════════════════════════════════════

class EmailSummary(BaseModel):
    summary: str
    key_points: List[str]
    action_items: List[str]
    deadlines: List[str]
    urgency: str                   # Low | Medium | High
    participants_mentioned: List[str]


class PreReadTask(BaseModel):
    title: str
    assigned_to: str               # name from participant list
    description: str
    due_before_meeting: bool


class FollowUpTask(BaseModel):
    task: str
    owner: str
    due_date_suggestion: str       # e.g. "within 2 days", "by EOW"
    priority: str                  # low | medium | high


class AgendaItem(BaseModel):
    topic: str
    time_minutes: int
    owner: str                     # auto-assigned from participant list
    outcome: str


class FullMeetingAgenda(BaseModel):
    meeting_title: str
    objective: str
    total_duration_minutes: int
    participants: List[str]
    pre_read_tasks: List[PreReadTask]
    agenda: List[AgendaItem]
    follow_up_tasks: List[FollowUpTask]


# ══════════════════════════════════════════════════════════════════
#  STAGE 1 — EMAIL SUMMARIZATION AGENT
# ══════════════════════════════════════════════════════════════════

def read_email() -> str:
    try:
        with open(EMAIL_INPUT_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        print(f"  [!] {EMAIL_INPUT_PATH} not found — using placeholder.")
        placeholder = (
            "Hi team, we need to hold a Q3 planning meeting. "
            "Attendees: Alice (PM), Bob (Dev), Carol (Design), Dave (QA). "
            "Deadline for milestone review is next Friday. "
            "Please prepare status updates. Urgency: High."
        )
        with open(EMAIL_INPUT_PATH, "w") as f:
            f.write(placeholder)
        return placeholder


def summarize_email(email_text: str) -> EmailSummary:
    print("  → Summarizing email & extracting participants...")
    system = """You are an Email Summarization Agent.
Extract: a 2-3 sentence summary, key points, action items, deadlines,
urgency (Low/Medium/High), and ALL participant names mentioned.
Return structured JSON matching the schema exactly."""

    response = client.beta.chat.completions.parse(
        model=MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": email_text},
        ],
        response_format=EmailSummary,
        temperature=0.2,
    )
    return response.choices[0].message.parsed


def save_email_summary(data: EmailSummary):
    path_json = os.path.join(OUTPUT_DIR, "email_summary.json")
    path_txt  = os.path.join(OUTPUT_DIR, "email_summary.txt")

    with open(path_json, "w") as f:
        f.write(data.model_dump_json(indent=2))

    with open(path_txt, "w") as f:
        f.write("EMAIL SUMMARY\n" + "=" * 45 + "\n\n")
        f.write(f"Urgency: {data.urgency}\n\n")
        f.write(f"Summary:\n{data.summary}\n\n")
        f.write("Key Points:\n")
        for p in data.key_points:
            f.write(f"  • {p}\n")
        f.write("\nAction Items:\n")
        for a in data.action_items:
            f.write(f"  • {a}\n")
        f.write("\nDeadlines:\n")
        for d in data.deadlines:
            f.write(f"  • {d}\n")
        f.write("\nParticipants Mentioned:\n")
        for p in data.participants_mentioned:
            f.write(f"  • {p}\n")

    print(f"     Saved → {path_json}, {path_txt}")


# ══════════════════════════════════════════════════════════════════
#  STAGE 2 — CALENDAR CONFLICT RESOLVER AGENT
# ══════════════════════════════════════════════════════════════════

DATETIME_FMTS = ["%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%d/%m/%Y %H:%M"]


def parse_dt(raw: str) -> Optional[datetime]:
    for fmt in DATETIME_FMTS:
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    return None


def load_calendar() -> list:
    if not os.path.exists(CALENDAR_INPUT_PATH):
        print(f"  [!] {CALENDAR_INPUT_PATH} not found — creating sample.")
        sample = (
            "title,start_time,end_time,priority,type,flexible\n"
            "Team Standup,2025-07-01 09:00,2025-07-01 09:30,high,meeting,no\n"
            "Client Call,2025-07-01 09:25,2025-07-01 10:00,high,meeting,no\n"
            "Code Review,2025-07-01 10:05,2025-07-01 11:00,medium,meeting,yes\n"
            "Lunch Break,2025-07-01 11:00,2025-07-01 12:00,low,personal,yes\n"
        )
        with open(CALENDAR_INPUT_PATH, "w") as f:
            f.write(sample)

    events = []
    with open(CALENDAR_INPUT_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader, 1):
            start = parse_dt(row.get("start_time", ""))
            end   = parse_dt(row.get("end_time", ""))
            if not start or not end:
                print(f"  [!] Row {i} skipped — bad datetime: {row}")
                continue
            events.append({
                "title":    row.get("title", "Untitled"),
                "start":    start,
                "end":      end,
                "priority": row.get("priority", "medium").lower(),
                "type":     row.get("type", "meeting"),
                "flexible": row.get("flexible", "no").lower() == "yes",
            })
    return sorted(events, key=lambda e: e["start"])


def detect_conflicts(events: list) -> list:
    conflicts = []
    for i in range(len(events)):
        for j in range(i + 1, len(events)):
            a, b = events[i], events[j]
            if b["start"] >= a["end"]:
                gap = int((b["start"] - a["end"]).total_seconds() / 60)
                if gap < BUFFER_MINUTES:
                    severity = "high" if "high" in (a["priority"], b["priority"]) else "medium"
                    suggestion = (
                        f"Consider moving '{b['title']}' — it starts only {gap}m after '{a['title']}' ends."
                        if b["flexible"] else
                        f"Buffer too tight between '{a['title']}' and '{b['title']}'. Review scheduling."
                    )
                    conflicts.append({
                        "event_a": a["title"], "event_b": b["title"],
                        "event_a_end": a["end"].strftime("%Y-%m-%d %H:%M"),
                        "event_b_start": b["start"].strftime("%Y-%m-%d %H:%M"),
                        "type": "no_buffer", "severity": severity,
                        "overlap_minutes": 0, "gap_minutes": gap,
                        "suggestion": suggestion,
                    })
            else:
                overlap = int((a["end"] - b["start"]).total_seconds() / 60)
                severity = "high" if "high" in (a["priority"], b["priority"]) else "medium"
                if b["flexible"]:
                    suggestion = f"Reschedule '{b['title']}' — it overlaps '{a['title']}' by {overlap}m."
                elif a["flexible"]:
                    suggestion = f"Reschedule '{a['title']}' — it overlaps '{b['title']}' by {overlap}m."
                else:
                    suggestion = "Requires human decision — neither event is flexible."
                conflicts.append({
                    "event_a": a["title"], "event_b": b["title"],
                    "event_a_end": a["end"].strftime("%Y-%m-%d %H:%M"),
                    "event_b_start": b["start"].strftime("%Y-%m-%d %H:%M"),
                    "type": "overlap", "severity": severity,
                    "overlap_minutes": overlap, "gap_minutes": 0,
                    "suggestion": suggestion,
                })
    return conflicts


def save_calendar_report(events: list, conflicts: list):
    path_json = os.path.join(OUTPUT_DIR, "conflicts.json")
    path_txt  = os.path.join(OUTPUT_DIR, "conflicts.txt")

    payload = {
        "generated_on": str(date.today()),
        "total_events": len(events),
        "conflicts": conflicts,
    }
    with open(path_json, "w") as f:
        json.dump(payload, f, indent=2)

    with open(path_txt, "w") as f:
        f.write(f"Calendar Conflict Report ({date.today()})\n")
        f.write("=" * 45 + "\n")
        f.write(f"Total events   : {len(events)}\n")
        f.write(f"Conflicts found: {len(conflicts)}\n\n")
        for idx, c in enumerate(conflicts, 1):
            f.write(f"[{idx}] {c['event_a']}  →  {c['event_b']}\n")
            f.write(f"    Type    : {c['type']}\n")
            f.write(f"    Severity: {c['severity'].upper()}\n")
            if c["overlap_minutes"]:
                f.write(f"    Overlap : {c['overlap_minutes']}m\n")
            else:
                f.write(f"    Gap     : {c['gap_minutes']}m\n")
            f.write(f"    Action  : {c['suggestion']}\n\n")

    print(f"     Saved → {path_json}, {path_txt}")
    return conflicts


# ══════════════════════════════════════════════════════════════════
#  STAGE 3 — MEETING AGENDA AGENT (ENHANCED)
# ══════════════════════════════════════════════════════════════════

def read_meeting_description() -> str:
    try:
        with open(MEETING_INPUT_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        print(f"  [!] {MEETING_INPUT_PATH} not found — using placeholder.")
        placeholder = "Q3 Planning meeting. 60 minutes. Define roadmap, assign feature owners, review blockers."
        with open(MEETING_INPUT_PATH, "w") as f:
            f.write(placeholder)
        return placeholder


def generate_full_agenda(
    meeting_text: str,
    participants: List[str],
    email_summary: EmailSummary,
    conflicts: list,
) -> FullMeetingAgenda:
    print("  → Generating enriched agenda with owners, pre-reads & follow-up tasks...")

    conflict_note = ""
    if conflicts:
        high = [c for c in conflicts if c["severity"] == "high"]
        conflict_note = (
            f"\n\nCALENDAR CONFLICTS TO CONSIDER: {len(conflicts)} conflict(s) detected "
            f"({len(high)} high severity). Suggestions: "
            + "; ".join(c["suggestion"] for c in conflicts[:3])
        )

    system = f"""You are an advanced Meeting Agenda Generator Agent.

PARTICIPANT LIST (use these exact names for owner assignment):
{json.dumps(participants)}

EMAIL CONTEXT:
- Urgency: {email_summary.urgency}
- Key points: {json.dumps(email_summary.key_points)}
- Action items from email: {json.dumps(email_summary.action_items)}
- Deadlines: {json.dumps(email_summary.deadlines)}
{conflict_note}

YOUR TASKS:
1. Generate a time-boxed meeting agenda. Sum of time_minutes MUST equal total duration.
2. Auto-assign each agenda item's 'owner' from the participant list — pick the most relevant person.
3. Create 'pre_read_tasks' — documents/prep work each participant should complete BEFORE the meeting.
4. Generate 'follow_up_tasks' — concrete action items to be completed AFTER the meeting, each with an owner and due date suggestion.
5. Populate 'participants' with the full participant list.

Rules:
- Owners must be names from the participant list only.
- Follow-up tasks must be actionable and specific.
- Pre-read tasks should be realistic and concise.
"""

    response = client.beta.chat.completions.parse(
        model=MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": meeting_text},
        ],
        response_format=FullMeetingAgenda,
        temperature=0.3,
    )
    return response.choices[0].message.parsed


def save_full_agenda(data: FullMeetingAgenda):
    path_json = os.path.join(OUTPUT_DIR, "agenda.json")
    path_txt  = os.path.join(OUTPUT_DIR, "agenda.txt")

    with open(path_json, "w") as f:
        f.write(data.model_dump_json(indent=2))

    with open(path_txt, "w") as f:
        f.write(f"MEETING AGENDA  ({date.today()})\n")
        f.write("=" * 50 + "\n\n")
        f.write(f"Title    : {data.meeting_title}\n")
        f.write(f"Objective: {data.objective}\n")
        f.write(f"Duration : {data.total_duration_minutes} minutes\n")
        f.write(f"Attendees: {', '.join(data.participants)}\n\n")

        # PRE-READ TASKS
        f.write("─" * 50 + "\n")
        f.write("PRE-READ TASKS (complete before meeting)\n")
        f.write("─" * 50 + "\n")
        for i, t in enumerate(data.pre_read_tasks, 1):
            f.write(f"{i}. [{t.assigned_to}] {t.title}\n")
            f.write(f"   {t.description}\n\n")

        # AGENDA
        f.write("─" * 50 + "\n")
        f.write("AGENDA\n")
        f.write("─" * 50 + "\n")
        for i, item in enumerate(data.agenda, 1):
            f.write(f"{i}. {item.topic}  ({item.time_minutes} min)\n")
            f.write(f"   Owner  : {item.owner}\n")
            f.write(f"   Outcome: {item.outcome}\n\n")

        # FOLLOW-UP TASKS
        f.write("─" * 50 + "\n")
        f.write("FOLLOW-UP TASK LIST\n")
        f.write("─" * 50 + "\n")
        for i, t in enumerate(data.follow_up_tasks, 1):
            f.write(f"{i}. [{t.priority.upper()}] {t.task}\n")
            f.write(f"   Owner: {t.owner}  |  Due: {t.due_date_suggestion}\n\n")

    print(f"     Saved → {path_json}, {path_txt}")


# ══════════════════════════════════════════════════════════════════
#  PIPELINE ORCHESTRATOR
# ══════════════════════════════════════════════════════════════════

def print_banner():
    print("\n" + "╔" + "═" * 58 + "╗")
    print("║   MEETING INTELLIGENCE PIPELINE v2.0" + " " * 20 + "║")
    print("╚" + "═" * 58 + "╝")


def print_summary(email: EmailSummary, conflicts: list, agenda: FullMeetingAgenda):
    print("\n" + "─" * 58)
    print("PIPELINE COMPLETE — RESULTS SUMMARY")
    print("─" * 58)
    print(f"  📧 Email Urgency     : {email.urgency}")
    print(f"  👥 Participants      : {', '.join(email.participants_mentioned) or 'none extracted'}")
    print(f"  📅 Calendar Conflicts: {len(conflicts)} detected")
    print(f"  📋 Agenda Items      : {len(agenda.agenda)}")
    print(f"  📚 Pre-Read Tasks    : {len(agenda.pre_read_tasks)}")
    print(f"  ✅ Follow-Up Tasks   : {len(agenda.follow_up_tasks)}")
    print(f"\n  Output files saved to: ./{OUTPUT_DIR}/")
    print("─" * 58 + "\n")


def main():
    if not os.environ.get("OPENAI_API_KEY"):
        print("ERROR: OPENAI_API_KEY environment variable not set.")
        sys.exit(1)

    print_banner()

    # ── STAGE 1: Email Summarization ────────────────────────────
    print("\n[1/3] EMAIL SUMMARIZATION AGENT")
    email_text    = read_email()
    email_summary = summarize_email(email_text)
    save_email_summary(email_summary)
    participants  = email_summary.participants_mentioned

    # ── STAGE 2: Calendar Conflict Detection ────────────────────
    print("\n[2/3] CALENDAR CONFLICT RESOLVER AGENT")
    events    = load_calendar()
    print(f"  → Loaded {len(events)} calendar events.")
    conflicts = detect_conflicts(events)
    print(f"  → {len(conflicts)} conflict(s) detected.")
    save_calendar_report(events, conflicts)

    # ── STAGE 3: Enhanced Meeting Agenda ────────────────────────
    print("\n[3/3] MEETING AGENDA AGENT (ENHANCED)")
    meeting_text  = read_meeting_description()
    agenda        = generate_full_agenda(
        meeting_text, participants, email_summary, conflicts
    )
    save_full_agenda(agenda)

    print_summary(email_summary, conflicts, agenda)


if __name__ == "__main__":
    main()