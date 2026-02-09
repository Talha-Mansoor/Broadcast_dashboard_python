import time
from io import StringIO
from datetime import datetime, date, timedelta

import pandas as pd
import requests
import streamlit as st
import hashlib

SHEET_ID = "1-SdgcIE4MvgTWWPWbVVHpd9pOWbT-ObtwsMMEvZ6nQ8"

# ----------------------------
# Google Sheets -> CSV loader
# ----------------------------
def sheet_csv_url(sheet_id: str, tab_name: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:csv&sheet={tab_name}"

@st.cache_data(ttl=30)  # refresh data every 30s


def _csv_hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()

def load_tab_live(tab_name: str, min_interval_sec: float = 1.0) -> pd.DataFrame:
    """
    Continuously polls the sheet (at most once per min_interval_sec).
    If CSV content changed, re-parse into a new DataFrame; otherwise reuse the last one.
    """
    url = sheet_csv_url(SHEET_ID, tab_name)

    # session cache
    ss_key = f"__sheet_cache__{tab_name}"
    now_ts = time.time()

    if ss_key not in st.session_state:
        st.session_state[ss_key] = {
            "last_fetch": 0.0,
            "last_hash": None,
            "df": None,
        }

    cache = st.session_state[ss_key]

    # throttle: don't fetch more than once per second
    if (now_ts - cache["last_fetch"]) < min_interval_sec and cache["df"] is not None:
        return cache["df"]

    r = requests.get(url, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"Failed to load tab '{tab_name}'. HTTP {r.status_code}")

    text = r.text
    h = _csv_hash(text)

    cache["last_fetch"] = now_ts

    # only rebuild df if the sheet changed
    if cache["last_hash"] != h or cache["df"] is None:
        df = pd.read_csv(StringIO(text))
        df.columns = [str(c).strip().lower() for c in df.columns]
        cache["df"] = df
        cache["last_hash"] = h

    return cache["df"]


# ----------------------------
# Time parsing helpers
# ----------------------------
def parse_time_of_day(t: str) -> timedelta | None:
    """Parse '19:40:00' into timedelta since midnight."""
    if pd.isna(t):
        return None
    s = str(t).strip()
    if not s:
        return None
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            return timedelta(hours=dt.hour, minutes=dt.minute, seconds=dt.second)
        except ValueError:
            continue
    return None

def parse_duration(d: str) -> timedelta | None:
    """Parse '0:00:45' or '00:00:45' into timedelta."""
    if pd.isna(d):
        return None
    s = str(d).strip()
    if not s:
        return None
    try:
        td = pd.to_timedelta(s)
        if pd.isna(td):
            return None
        return td.to_pytimedelta()
    except Exception:
        return None

COL_CURRENT   = "#2E7D32"  # deep green
COL_NEXT      = "#F59E0B"  # amber/orange
COL_COUNTDOWN = "#7C3AED"  # purple
COL_REMAIN    = "#2563EB"  # blue


def _text_color_for_bg(bg: str) -> str:
    bg = bg.lstrip("#")
    r = int(bg[0:2], 16); g = int(bg[2:4], 16); b = int(bg[4:6], 16)
    # perceived luminance
    lum = 0.2126*r + 0.7152*g + 0.0722*b
    return "#0b0f14" if lum > 150 else "#f8fafc"

def tile(title: str, body: str, sub: str | None = None, bg="#9fcdf2"):
    fg = _text_color_for_bg(bg)
    st.markdown(
        f"""
        <div style="
            background:{bg};
            color:{fg};
            border:2px solid rgba(255,255,255,0.08);
            border-radius:10px;
            padding:26px;
            min-height:180px;
            box-shadow:0 10px 30px rgba(0,0,0,0.25);
            display:flex;
            flex-direction:column;
            justify-content:center;
        ">
          <div style="font-size:18px; opacity:0.9; margin-bottom:10px;">{title}</div>
          <div style="font-size:44px; font-weight:800; line-height:1.05;">{body}</div>
          {f'<div style="font-size:18px; opacity:0.92; margin-top:12px;">{sub}</div>' if sub else ''}
        </div>
        """,
        unsafe_allow_html=True
    )


# ----------------------------
# Segment logic
# ----------------------------
def compute_segments(program_df: pd.DataFrame, selected_day=None):
    df = program_df.copy()

    # optional filter by day if column exists
    if "day" in df.columns and selected_day not in (None, "All"):
        df = df[df["day"] == selected_day]

    # normalize key cols
    for col in ["type", "segment", "air", "duration", "status"]:
        if col not in df.columns:
            df[col] = None

    # parse schedule
    today = date.today()
    df["_air_td"] = df["air"].apply(parse_time_of_day)
    df["_dur_td"] = df["duration"].apply(parse_duration)

    def start_dt(td):
        if td is None:
            return None
        return datetime.combine(today, datetime.min.time()) + td

    df["_start"] = df["_air_td"].apply(start_dt)
    df["_end"] = df.apply(
        lambda r: (r["_start"] + r["_dur_td"]) if (r["_start"] is not None and r["_dur_td"] is not None) else None,
        axis=1
    )

    # sort by schedule
    if df["_start"].notna().any():
        df = df.sort_values(by=["_start"], na_position="last").reset_index(drop=True)
    elif "index" in df.columns:
        df = df.sort_values(by=["index"], na_position="last").reset_index(drop=True)
    else:
        df = df.reset_index(drop=True)

    now = datetime.now()

    # ✅ IMPORTANT CHANGE:
    # Do NOT prefer type == LIVE. Determine CURRENT strictly by time window.
    current_row = None

    in_window = df[(df["_start"].notna()) & (df["_end"].notna()) & (df["_start"] <= now) & (now < df["_end"])]
    if len(in_window) > 0:
        current_row = in_window.iloc[-1]  # most recent that started and hasn't ended
    else:
        # If we're between segments, treat "current" as the most recent started segment
        started = df[df["_start"].notna() & (df["_start"] <= now)]
        if len(started) > 0:
            current_row = started.iloc[-1]

    # determine next row
    next_row = None
    if current_row is not None and current_row.get("_start") is not None:
        after = df[df["_start"].notna() & (df["_start"] > current_row["_start"])]
        if len(after) > 0:
            next_row = after.iloc[0]
    else:
        future = df[df["_start"].notna() & (df["_start"] > now)]
        if len(future) > 0:
            next_row = future.iloc[0]

    # countdown until next segment starts
    countdown = None
    if next_row is not None and next_row.get("_start") is not None:
        countdown = next_row["_start"] - now

    # ✅ remaining should be "rows after current", not "start > now"
    if current_row is not None and current_row.get("_start") is not None:
        remaining = int((df["_start"].notna() & (df["_start"] > current_row["_start"])).sum())
    else:
        remaining = int(df["_start"].notna().sum())

    return df, current_row, next_row, countdown, remaining, now

def fmt_td(td: timedelta | None) -> str:
    if td is None:
        return "—"
    total_seconds = int(td.total_seconds())
    if total_seconds < 0:
        total_seconds = 0
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"

# ----------------------------
# App
# ----------------------------
st.set_page_config(page_title="Live Dashboard", layout="wide")

# ✅ Replace deprecated experimental_set_query_params
st.query_params["_t"] = str(int(time.time()))

with st.sidebar:
    st.header("Controls")
    st.caption("Data refresh: checks every 1s (updates only if changed). UI refresh: every 1s.")

    if st.button("Force data refresh now"):
        st.cache_data.clear()

try:
    program = load_tab_live("Program", min_interval_sec=1.0)

except Exception as e:
    st.error(f"Failed to load Program tab: {e}")
    st.stop()

selected_day = None
if "day" in program.columns:
    days = sorted([x for x in program["day"].dropna().unique().tolist()])
    with st.sidebar:
        selected_day = st.selectbox("Day", ["All"] + days, index=0)

df, current_row, next_row, countdown, remaining, now = compute_segments(program, selected_day)

st.title("Live Rundown Dashboard")
st.caption(f"Local time: {now.strftime('%Y-%m-%d %H:%M:%S')}")

col1, col2 = st.columns(2)
col3, col4 = st.columns(2)

with col1:
    if current_row is None:
        tile("Current Segment:", "—", "No time window match yet", bg=COL_CURRENT)
    else:
        tile("Current Segment:", str(current_row.get("segment", "—")), bg=COL_CURRENT)

with col2:
    if next_row is None:
        tile("Next segment", "—", "Next segment duration: —", bg=COL_NEXT)
    else:
        tile(
            "Next segment",
            str(next_row.get("segment", "—")),
            f"Next segment duration: {next_row.get('duration','—')}",
            bg=COL_NEXT
        )

with col3:
    # optional: go red when very close to switching
    bg = COL_COUNTDOWN
    if countdown is not None and countdown.total_seconds() <= 10:
        bg = "#DC2626"  # red
    tile("Time until next segment", fmt_td(countdown), bg=bg)

with col4:
    tile("Segments remaining", str(remaining), bg=COL_REMAIN)


with st.expander("Program (filtered)"):
    show_cols = [c for c in ["day", "index", "type", "segment", "air", "duration", "status", "file"] if c in df.columns]
    st.dataframe(df[show_cols], use_container_width=True)

from streamlit_autorefresh import st_autorefresh
st_autorefresh(interval=250, key="tick")  # refresh 4x/second


#TODO
#rolling table with highlights of current and next segment. max 10 rows displayed
#instrument to control live to recorded transition. button to go to next segment. when its live it shouldnt automatically go to next. 
# different colors for status like in sheet
#Segments remaining add another block for time till end of session
#Next segment should mention if its live or recorded
#last one doesnt countdown,
#
