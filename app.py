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
st.caption("Idee eintippen → Gemini schreibt Skript → 2 flüssige Stimmen & Untertitel")

gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
if not gemini_key and "GEMINI_API_KEY" in st.secrets:
    gemini_key = str(st.secrets["GEMINI_API_KEY"]).strip()

with st.expander("🔑 Gemini API-Key (optional überschreiben)", expanded=not gemini_key):
    gemini_key = st.text_input("GEMINI_API_KEY", value=gemini_key, type="password")

idea = st.text_area(
    "Deine Idee für das TikTok",
    placeholder="z. B. Streit zwischen Frau und Mann über Haushalt und Geld",
    height=100,
)

col1, col2 = st.columns(2)
with col1:
    voice_female = st.selectbox(
        "Stimme 1 (Frau)",
        ["de-DE-KatjaNeural", "de-DE-AmalaNeural"],
        index=0,
    )
with col2:
    voice_male = st.selectbox(
        "Stimme 2 (Mann)",
        ["de-DE-ConradNeural", "de-DE-KillianNeural"],
        index=0,
    )

target_seconds = st.slider("Ziel-Länge (Sekunden)", 15, 60, 30, step=5)


def generate_script(api_key: str, topic: str, seconds: int) -> dict:
    client = genai.Client(api_key=api_key)
    prompt = (
        f"Schreibe einen kurzen, natürlichen TikTok-Dialog auf Deutsch zu: '{topic}'. "
        f"Ziel-Länge ca. {seconds} Sekunden (ca. {int(seconds * 2.0)} Wörter). "
        "Nutze exakt abwechselnde Zeilen im Format:\n"
        "Frau: ...\n"
        "Mann: ...\n"
        "Keine eckigen Klammern, keine Regieanweisungen, keine Emojis in narration. "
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


def parse_dialogue_lines(text: str, female_voice: str, male_voice: str) -> list[tuple[str, str, str]]:
    lines: list[tuple[str, str, str]] = []
    current_role = "Frau"
    current_voice = female_voice

    male_labels = {"mann", "sprecher", "er", "ehemann", "freund", "partner", "vater"}
    female_labels = {"frau", "sprecherin", "sie", "erzählerin", "ehefrau", "freundin", "partnerin", "mutter"}

    # Falls Gemini alles in eine Zeile schreibt, vor Rollennamen umbrechen
    normalized = re.sub(
        r"\s+(?=(?:Frau|Mann|Ehefrau|Ehemann|Sprecherin|Sprecher)\s*:)",
        "\n",
        text,
        flags=re.IGNORECASE,
    )

    for raw_line in normalized.splitlines():
        line = re.sub(r"\[[^\]]*\]|\([^\)]*\)|\*[^\*]*\*", " ", raw_line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue

        match = re.match(r"^([A-Za-zÄÖÜäöüß]{2,15})\s*:\s*(.+)$", line)
        if match:
            label = match.group(1).strip().lower()
            speech = match.group(2).strip()
            if label in male_labels:
                current_role, current_voice = "Mann", male_voice
            elif label in female_labels:
                current_role, current_voice = "Frau", female_voice
            line = speech

        # Fallback: Wenn noch kein Wechsel stattfand, abwechselnd zuweisen
        if line:
            lines.append((current_role, current_voice, line))

    roles_used = {r for r, _, _ in lines}
    if len(lines) >= 2 and len(roles_used) == 1:
        alternated = []
        for idx, (_, _, speech) in enumerate(lines):
            if idx % 2 == 1:
                alternated.append(("Mann", male_voice, speech))
            else:
                alternated.append(("Frau", female_voice, speech))
        return alternated

    return lines or [("Frau", female_voice, text.strip())]


async def synth_tts_wav(text: str, voice_name: str, out_wav: Path, workdir: Path) -> None:
    tmp_mp3 = workdir / f"tmp_{out_wav.stem}.mp3"
    communicate = edge_tts.Communicate(text=text, voice=voice_name)
    await communicate.save(str(tmp_mp3))

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(tmp_mp3),
            "-af", "aresample=24000,apad=pad_dur=0.18",
            "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le",
            str(out_wav),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ]
    return float(subprocess.check_output(cmd, text=True).strip())


async def build_multi_voice_audio(
    dialogue: list[tuple[str, str, str]], workdir: Path
) -> tuple[Path, list[tuple[str, str, float, float]]]:
    wav_files: list[Path] = []
    segments: list[tuple[str, str, float, float]] = []
    cursor = 0.0

    for i, (role, voice_name, text) in enumerate(dialogue):
        part_wav = workdir / f"part_{i}.wav"
        await synth_tts_wav(text, voice_name, part_wav, workdir)
        dur = get_audio_duration(part_wav)
        wav_files.append(part_wav)
        segments.append((role, text, cursor, cursor + dur))
        cursor += dur

    list_file = workdir / "parts.txt"
    list_file.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in wav_files),
        encoding="utf-8",
    )

    merged_wav = workdir / "voice_merged.wav"
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(list_file),
            "-c:a", "pcm_s16le",
            str(merged_wav),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    return merged_wav, segments


def build_srt_from_segments(segments: list[tuple[str, str, float, float]], srt_path: Path) -> None:
    def fmt_ts(sec: float) -> str:
        ms = int(max(0, sec) * 1000)
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    entries = []
    idx = 1
    for role, text, seg_start, seg_end in segments:
        words = text.split()
        if not words:
            continue
        chunks = [" ".join(words[i:i + 5]) for i in range(0, len(words), 5)]
        step = (seg_end - seg_start) / len(chunks)
        for c_i, chunk in enumerate(chunks):
            start = seg_start + c_i * step
            end = min(seg_end, seg_start + (c_i + 1) * step)
            entries.append(f"{idx}\n{fmt_ts(start)} --> {fmt_ts(end)}\n{role}: {chunk}\n")
            idx += 1

    srt_path.write_text("\n".join(entries) or "1\n00:00:00,000 --> 00:00:03,000\n \n", encoding="utf-8")


def render_tiktok(audio_wav: Path, srt_path: Path, out_mp4: Path, workdir: Path) -> None:
    duration = get_audio_duration(audio_wav)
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
            "-i", str(audio_wav),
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
            st.write("1/3 Gemini schreibt Dialog...")
            plan = generate_script(gemini_key, idea.strip(), target_seconds)
            narration = (plan.get("narration") or idea).strip()
            dialogue = parse_dialogue_lines(narration, voice_female, voice_male)

            with tempfile.TemporaryDirectory() as tmp:
                workdir = Path(tmp)
                srt_path = workdir / "subs.srt"
                out_mp4 = workdir / "tiktok.mp4"

                st.write("2/3 Generiere WAV-Dialog (edge-tts + ffmpeg)...")
                merged_audio, segments = asyncio.run(build_multi_voice_audio(dialogue, workdir))

                st.write("3/3 Rendere 9:16-Video & Untertitel...")
                build_srt_from_segments(segments, srt_path)
                render_tiktok(merged_audio, srt_path, out_mp4, workdir)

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

        with st.expander("📝 Erkannter Dialog, Caption & Hashtags"):
            st.write("\n".join(f"{role}: {t}" for role, _, t in dialogue))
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
