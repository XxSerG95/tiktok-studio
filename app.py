import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import edge_tts
import requests
import streamlit as st
from google import genai
from google.genai import types

st.set_page_config(page_title="TikTok Studio", page_icon="🎬", layout="centered")
st.title("🎬 TikTok Generator (mit Gemini)")
st.caption("Idee eintippen → Gemini schreibt Skript → Stimme, Clips & Untertitel (ohne Pexels-Key)")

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
    voice = st.selectbox(
        "Deutsche Stimme",
        ["de-DE-KatjaNeural", "de-DE-ConradNeural", "de-DE-AmalaNeural"],
        index=0,
    )
with col2:
    target_seconds = st.slider("Ziel-Länge (Sekunden)", 15, 60, 35, step=5)


def generate_script(api_key: str, topic: str, seconds: int) -> dict:
    client = genai.Client(api_key=api_key)
    prompt = (
        f"Erstelle ein TikTok-Skript auf Deutsch zu: '{topic}'. "
        f"Ziel-Länge ca. {seconds} Sekunden (ca. {int(seconds * 2.2)} Wörter). "
        "Starker Hook in den ersten 2 Sekunden, kurze Sätze, kein Intro-Gelaber. "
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


async def synth_tts(text: str, voice_name: str, out_mp3: Path) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice_name)
    await communicate.save(str(out_mp3))


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return float(out)


def build_srt_from_text(text: str, total_duration: float, srt_path: Path) -> None:
    words = text.split()
    if not words:
        srt_path.write_text("1\n00:00:00,000 --> 00:00:03,000\n \n", encoding="utf-8")
        return

    chunks = [" ".join(words[i:i + 5]) for i in range(0, len(words), 5)]
    step = total_duration / len(chunks)

    def fmt_ts(sec: float) -> str:
        ms = int(max(0, sec) * 1000)
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines = []
    for i, chunk in enumerate(chunks, start=1):
        start = i * step - step
        end = min(total_duration, i * step)
        lines.append(f"{i}\n{fmt_ts(start)} --> {fmt_ts(end)}\n{chunk}\n")
    srt_path.write_text("\n".join(lines), encoding="utf-8")


def render_tiktok_without_pexels(audio_mp3: Path, srt_path: Path, out_mp4: Path, workdir: Path) -> None:
    duration = get_audio_duration(audio_mp3)
    bg_video = workdir / "bg.mp4"

    # Sanfter, animierter dunkler Verlaufshintergrund in 9:16 (kein API-Key nötig)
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
    style = "FontName=DejaVu Sans,FontSize=24,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=3,Outline=2,Alignment=2,MarginV=240"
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

            with tempfile.TemporaryDirectory() as tmp:
                workdir = Path(tmp)
                audio_mp3 = workdir / "voice.mp3"
                srt_path = workdir / "subs.srt"
                out_mp4 = workdir / "tiktok.mp4"

                st.write("2/3 Generiere deutsche Stimme (edge-tts)...")
                asyncio.run(synth_tts(narration, voice, audio_mp3))

                st.write("3/3 Rendere 9:16-Video & Untertitel (ffmpeg)...")
                duration = get_audio_duration(audio_mp3)
                build_srt_from_text(narration, duration, srt_path)
                render_tiktok_without_pexels(audio_mp3, srt_path, out_mp4, workdir)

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
            st.write(narration)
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
