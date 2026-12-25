import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import edge_tts
import streamlit as st
from google import genai
from google.genai import types

st.set_page_config(page_title="TikTok Studio", page_icon="🎬", layout="centered")
st.title("🎬 TikTok Generator (mit Gemini)")
st.caption("Idee eintippen → Gemini schreibt Skript → 2 Stimmen & Untertitel (ohne Pexels-Key)")

gemini_key = os.getenv("GEMINI_API_KEY", "").strip()

with st.expander("🔑 Gemini API-Key (optional überschreiben)", expanded=not gemini_key):
    gemini_key = st.text_input("GEMINI_API_KEY", value=gemini_key, type="password")

idea = st.text_area(
    "Deine Idee für das TikTok",
    placeholder="z. B. 3 Gründe, warum Leute beim Sparen an der falschen Stelle kürzen",
    height=100,
)

col1, col2 = st.columns(2)
with col1:
    voice_female = st.selectbox(
        "Stimme 1 (Frau / Erzähler)",
        ["de-DE-KatjaNeural", "de-DE-AmalaNeural", "de-DE-ConradNeural"],
        index=0,
    )
with col2:
    voice_male = st.selectbox(
        "Stimme 2 (Mann / Partner)",
        ["de-DE-ConradNeural", "de-DE-KatjaNeural", "de-DE-AmalaNeural"],
        index=0,
    )

target_seconds = st.slider("Ziel-Länge (Sekunden)", 15, 60, 35, step=5)


def generate_script(api_key: str, topic: str, seconds: int) -> dict:
    client = genai.Client(api_key=api_key)
    prompt = (
        f"Erstelle ein TikTok-Skript auf Deutsch zu: '{topic}'. "
        f"Ziel-Länge ca. {seconds} Sekunden (ca. {int(seconds * 2.1)} Wörter). "
        "Starker Hook in den ersten 2 Sekunden, kurze natürliche Sätze, kein Intro-Gelaber. "
        "Schreibe KEINE eckigen Klammern oder Regieanweisungen wie [wütend]. "
        "Wenn es ein Dialog ist, nutze Zeilen wie 'Frau: ...' und 'Mann: ...'. "
        "Gib AUSSCHLIESSLICH gültiges JSON zurück mit den Keys: "
        "'hook', 'narration', 'caption', 'hashtags' (Liste ohne #)."
    )
    resp = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    raw = (resp.text or "").strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            raise ValueError(f"Gemini lieferte kein parsebares JSON: {raw[:300]}")
        return json.loads(match.group(0))


def parse_dialogue_lines(text: str, female_voice: str, male_voice: str) -> list[tuple[str, str]]:
    lines = []
    current_voice = female_voice

    for raw_line in text.splitlines():
        line = re.sub(r"\[[^\]]*\]", " ", raw_line)
        line = re.sub(r"\([^\)]*\)", " ", line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue

        match = re.match(
            r"^(frau|sprecherin|sie|erzählerin|mann|sprecher|er| Ehemann)\s*:\s*(.+)$",
            line,
            flags=re.IGNORECASE,
        )
        if match:
            role = match.group(1).strip().lower()
            speech = match.group(2).strip()
            if role in {"mann", "sprecher", "er", "ehemann"}:
                current_voice = male_voice
            else:
                current_voice = female_voice
            line = speech

        if line:
            lines.append((current_voice, line))

    if not lines:
        cleaned = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", text)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        lines.append((female_voice, cleaned or text.strip()))

    return lines


async def synth_tts(text: str, voice_name: str, out_mp3: Path) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice_name, rate="+4%")
    await communicate.save(str(out_mp3))


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return float(out)


def build_srt_from_segments(segments: list[tuple[str, float, float]], srt_path: Path) -> None:
    def fmt_ts(sec: float) -> str:
        ms = int(max(0, sec) * 1000)
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    entries = []
    idx = 1
    for text, seg_start, seg_end in segments:
        words = text.split()
        if not words:
            continue
        chunks = [" ".join(words[i:i + 5]) for i in range(0, len(words), 5)]
        step = (seg_end - seg_start) / len(chunks)
        for c_i, chunk in enumerate(chunks):
            start = seg_start + c_i * step
            end = min(seg_end, seg_start + (c_i + 1) * step)
            entries.append(f"{idx}\n{fmt_ts(start)} --> {fmt_ts(end)}\n{chunk}\n")
            idx += 1

    srt_path.write_text("\n".join(entries) or "1\n00:00:00,000 --> 00:00:03,000\n \n", encoding="utf-8")


def render_tiktok_without_pexels(audio_mp3: Path, srt_path: Path, out_mp4: Path, workdir: Path) -> None:
    duration = get_audio_duration(audio_mp3)
    bg_video = workdir / "bg.mp4"

    lavfi_expr = (
        "hue=h='t*12':s=0.4,"
        "geq=r='18+12*sin(2*PI*Y/1920+T)':g='20+10*cos(2*PI*X/1080+T*0.7)':b='34+18*sin(2*PI*(X+Y)/2400+T*0.5)',"
        "format=yuv420p"
    )
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c=#12131a:s=1080x1920:r=30:d={duration:.2f}",
            "-vf", lavfi_expr,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            str(bg_video),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )

    escaped_srt = str(srt_path).replace("\\", "/").replace(":", "\\:")
    style = (
        "FontName=DejaVu Sans,FontSize=24,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=3,Outline=2,Alignment=2,MarginV=240"
    )
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(bg_video),
            "-i", str(audio_mp3),
            "-vf", f"subtitles='{escaped_srt}':force_style='{style}'",
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest",
            str(out_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


async def build_multi_voice_audio(dialogue: list[tuple[str, str]], workdir: Path) -> tuple[Path, list[tuple[str, float, float]]]:
    part_files: list[tuple[str, Path, float]] = []
    cursor = 0.0
    segments: list[tuple[str, float, float]] = []

    for i, (voice_name, text) in enumerate(dialogue):
        part_mp3 = workdir / f"part_{i}.mp3"
        await synth_tts(text, voice_name, part_mp3)
        dur = get_audio_duration(part_mp3)
        part_files.append((text, part_mp3, dur))
        segments.append((text, cursor, cursor + dur))
        cursor += dur

    list_file = workdir / "parts.txt"
    list_file.write_text(
        "\n".join(f"file '{p.as_posix()}'" for _, p, _ in part_files),
        encoding="utf-8",
    )

    merged_mp3 = workdir / "voice_merged.mp3"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(list_file),
            "-c:a", "libmp3lame", "-q:a", "2",
            str(merged_mp3),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    return merged_mp3, segments


if st.button("🚀 TikTok erstellen", type="primary", use_container_width=True):
    if not gemini_key:
        st.error("Bitte GEMINI_API_KEY setzen.")
        st.stop()
    if not idea.strip():
        st.warning("Bitte zuerst eine Idee eintippen.")
        st.stop()

    try:
        with st.status("Arbeite an deinem Video...", expanded=True) as status:
            st.write("1/3 Gemini schreibt Skript...")
            plan = generate_script(gemini_key, idea.strip(), target_seconds)
            narration = (plan.get("narration") or idea).strip()
            dialogue = parse_dialogue_lines(narration, voice_female, voice_male)

            with tempfile.TemporaryDirectory() as tmp:
                workdir = Path(tmp)
                srt_path = workdir / "subs.srt"
                out_mp4 = workdir / "tiktok.mp4"

                st.write("2/3 Generiere Dialog-Stimmen (edge-tts)...")
                merged_audio, segments = asyncio.run(build_multi_voice_audio(dialogue, workdir))

                st.write("3/3 Rendere 9:16-Video & Untertitel (ffmpeg)...")
                build_srt_from_segments(segments, srt_path)
                render_tiktok_without_pexels(merged_audio, srt_path, out_mp4, workdir)

                video_bytes = out_mp4.read_bytes()
            status.update(label="Fertig!", state="complete", expanded=False)

        st.video(video_bytes)
        st.download_button(
            "⬇️ Video herunterladen (.mp4)",
            data=video_bytes,
            file_name="tiktok_export.mp4",
            mime="video/mp4",
            use_container_width=True,
        )

        with st.expander("📝 Skript, Caption & Hashtags"):
            if plan.get("hook"):
                st.markdown(f"**Hook:** {plan['hook']}")
            st.write("\n".join(f"{'Mann' if v == voice_male else 'Frau'}: {t}" for v, t in dialogue))
            if plan.get("caption"):
                st.markdown(f"**Caption:** {plan['caption']}")
            tags = plan.get("hashtags") or []
            if tags:
                st.code(" ".join(f"#{t.lstrip('#')}" for t in tags))

    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"").decode("utf-8", errors="ignore")[-600:]
        st.error(f"FFmpeg-Fehler: {err or e}")
    except Exception as e:
        st.error(f"Fehler: {e}")
