#!/usr/bin/env python3
"""Map CNC Y-jog logs onto the measured straw centerline and render one
video + one time-plot PNG per jog run.

Assumptions (confirmed with the experimenter):
- The CNC pulls the bot through the straw with a thread, so the CNC distance
  (positive_y_distance_mm) is distance ALONG THE STRAW'S CURVE (arc length).
- CNC distance 0 is exactly at the start tip, no offset.
- The bot starts at the FIRST row of the centerline CSV (tag-frame y ~ +88 mm,
  which is the BOTTOM of the photo) and runs ~110 mm of straight straw before
  the bendy section. So bot arc position = s_mm, no flipping needed.
- The straw is drawn as seen in the photo (pixel coords -> mm, image y down),
  so the start tip is at the bottom of the screen and the bot moves upward.

Usage:
    python visualize_jog_on_straw.py                 # all cnc_y_jog_*mmps_*.csv in the parent folder
    python visualize_jog_on_straw.py run1.csv ...    # specific jog logs
Options: --centerline PATH  --out DIR  --exag N  --fps N  --no-video
"""

import argparse
import csv
import re
from pathlib import Path

import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import animation
from matplotlib.ticker import FuncFormatter
import imageio_ffmpeg

plt.rcParams["animation.ffmpeg_path"] = imageio_ffmpeg.get_ffmpeg_exe()
plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["Times New Roman", "STIXGeneral", "DejaVu Serif"],
    "mathtext.fontset": "stix",
    "axes.linewidth": 0.8,
    "xtick.direction": "in",
    "ytick.direction": "in",
    "xtick.top": True,
    "ytick.right": True,
    "legend.frameon": True,
    "legend.framealpha": 1.0,
    "legend.edgecolor": "0.8",
    "legend.fancybox": False,
})

EVENT_LABELS = {
    "q_stop": "Manual stop (final sample)",
    "target_reached": "Target distance reached (final sample)",
    "travel_cap": "Travel limit reached (final sample)",
    "jog_complete": "Jog complete (final sample)",
}

HERE = Path(__file__).resolve().parent
DEFAULT_CENTERLINE = HERE / "20261217_160601_photo_2_crop_centerline.csv"
DEFAULT_RESULTS = HERE / "results.csv"

STRAW_DIAMETER_MM = 9.2
BEND_THRESHOLD_MM = 1.0  # |sideways offset| above this counts as "bendy section"

# Colors (reference palette, light mode)
C_TEXT = "#000000"
C_TEXT2 = "#444444"
C_GRID = "#e8e8e8"
C_BOT = "#257de0"       # bot / covered path
C_BEND = "#f47230"      # curved-region shading
C_PAST = "#c62828"      # straw end
C_STRAW = "#d9d9d9"
C_STRAW_EDGE = "#a6a6a6"


# ----------------------------------------------------------------------------
# Data loading
# ----------------------------------------------------------------------------
def read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def load_centerline(path, results_path):
    rows = read_csv(path)
    s = np.array([float(r["s_mm"]) for r in rows])
    px = np.array([float(r["px"]) for r in rows])
    py = np.array([float(r["py"]) for r in rows])

    # mm/px from results.csv row whose timestamp prefixes the centerline file
    mmpp = None
    stamp = Path(path).name.split("_photo")[0]
    for r in read_csv(results_path):
        if r["timestamp"] == stamp:
            mmpp = float(r["mm_per_px"])
    if mmpp is None:
        # fall back: arc length in px vs s_mm
        mmpp = s[-1] / np.sum(np.hypot(np.diff(px), np.diff(py)))

    # Photo orientation: x right, image-y down -> screen-up = -py.
    X = (px - px[0]) * mmpp
    Y = -(py - py[0]) * mmpp
    # Split into "along" (start->end tip chord, screen up) and "sideways"
    # (perpendicular, + = to the right as seen in the photo).
    chord = np.array([X[-1], Y[-1]])
    L = np.linalg.norm(chord)
    e_up = chord / L
    e_right = np.array([e_up[1], -e_up[0]])
    along = X * e_up[0] + Y * e_up[1]
    side = X * e_right[0] + Y * e_right[1]
    return dict(s=s, along=along, side=side, arc=s[-1], chord=L, mmpp=mmpp)


def load_jog(path):
    rows = read_csv(path)
    t = np.array([int(r["elapsed_ms"]) for r in rows]) / 1000.0
    d = np.array([float(r["positive_y_distance_mm"]) for r in rows])
    y = np.array([float(r["machine_y_mm"]) for r in rows])
    ev = [r["event"] for r in rows]
    m = re.search(r"cnc_y_jog_(\d+)mmps_(\d{8})_(\d{6})", Path(path).name)
    speed = int(m.group(1)) if m else None
    if m:
        dt = m.group(2)
        hms = m.group(3)
        when = f"{dt[:4]}-{dt[4:6]}-{dt[6:]} {hms[:2]}:{hms[2:4]}:{hms[4:]} PT"
        tag = f"{speed}mmps_{hms}"
    else:
        when, tag = "", Path(path).stem
    return dict(t=t, d=d, y=y, ev=ev, speed=speed, when=when, tag=tag,
                name=Path(path).name)


def bend_range(cl):
    """Bendy section = where the centerline departs from the straight part's
    axis. The axis is a line fit to side-vs-along, refit after dropping
    outliers (the bends) so it follows the straight stretches."""
    a, sd = cl["along"], cl["side"]
    keep = np.ones_like(a, bool)
    for _ in range(5):
        k, b = np.polyfit(a[keep], sd[keep], 1)
        res = sd - (k * a + b)
        keep = np.abs(res) < 2 * BEND_THRESHOLD_MM
    idx = np.where(np.abs(res) > BEND_THRESHOLD_MM)[0]
    if len(idx) == 0:
        return None
    return cl["s"][idx[0]], cl["s"][idx[-1]]


# ----------------------------------------------------------------------------
# Plot helpers
# ----------------------------------------------------------------------------
def style_axis(ax):
    for sp in ax.spines.values():
        sp.set_color(C_TEXT)
        sp.set_linewidth(0.8)
    ax.tick_params(colors=C_TEXT, labelsize=10, length=4, width=0.8)
    ax.grid(True, color=C_GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def panel_label(ax, text):
    ax.text(-0.075, 1.04, text, transform=ax.transAxes, fontsize=13,
            fontweight="bold", va="bottom", ha="left", color=C_TEXT)


def time_plots(ax_s, ax_v, cl, jog, bend, tt, s_bot, side_bot, cursor=False):
    """Draw the two time plots. Returns artists that the animation updates."""
    arc = cl["arc"]
    t_end = tt[-1]
    d_max = max(jog["d"].max(), arc) + 6

    # time window in which the bot is inside the bendy section
    t_bend = None
    if bend:
        inside = (s_bot >= bend[0]) & (s_bot <= bend[1])
        if inside.any():
            t_bend = (tt[inside][0], tt[inside][-1])

    dt_med = np.median(np.diff(jog["t"]))
    dense = dt_med < 0.2
    mk = (dict(marker="o", ms=2.6, mfc=C_TEXT, mec=C_TEXT, mew=0) if dense else
          dict(marker="o", ms=4.5, mfc="white", mec=C_TEXT, mew=0.9))
    base_c, base_w = ("#9e9e9e", 1.0) if cursor else (C_BOT, 1.6)
    stop = np.array([e not in ("sample", "start") for e in jog["ev"]])

    # --- (a) arc-length position vs time
    style_axis(ax_s)
    if t_bend:
        for a in (ax_s, ax_v):
            a.axvspan(*t_bend, color=C_BEND, alpha=0.10, lw=0, zorder=0)
        ax_s.text((t_bend[0] + t_bend[1]) / 2, 0.03 * d_max, "curved region",
                  ha="center", va="bottom", fontsize=9.5, style="italic", color=C_TEXT2)
    ax_s.axhline(arc, color=C_PAST, lw=0.9, ls="--", zorder=1)
    ax_s.text(0.012 * t_end, arc + 1.5, f"straw end, $s$ = {arc:.1f} mm",
              color=C_PAST, fontsize=9.5, va="bottom")
    ax_s.plot(tt, np.interp(tt, jog["t"], jog["d"]), color=base_c, lw=base_w,
              zorder=2, label="Linear interpolation")
    ax_s.plot(jog["t"][~stop], jog["d"][~stop], ls="none", zorder=6,
              label=f"Measured ($\\Delta t$ = {dt_med:.2g} s)", **mk)
    if stop.any():
        ax_s.plot(jog["t"][stop], jog["d"][stop], ls="none", marker="s", ms=6,
                  mfc="white", mec=C_TEXT, mew=1.1, zorder=7,
                  label=EVENT_LABELS.get(jog["ev"][-1], jog["ev"][-1]))
    ax_s.set_xlim(0, t_end)
    ax_s.set_ylim(0, d_max)
    ax_s.set_ylabel("Arc-length position, $s$ (mm)", fontsize=11)
    ax_s.legend(loc="lower right", fontsize=9)

    # --- (b) lateral offset of centerline at robot position vs time
    style_axis(ax_v)
    ax_v.axhline(0, color=C_TEXT, lw=0.6, zorder=1)
    ax_v.plot(tt, side_bot, color=base_c, lw=base_w, zorder=2)
    s_logged = np.clip(jog["d"], 0, arc)
    ax_v.plot(jog["t"], np.interp(s_logged, cl["s"], cl["side"]), ls="none",
              zorder=6, **mk)
    ax_v.set_xlim(0, t_end)
    lim = np.abs(cl["side"]).max() + 2
    ax_v.set_ylim(-lim, lim)
    ax_v.set_xlabel("Time, $t$ (s)", fontsize=11)
    ax_v.set_ylabel("Lateral offset, $x_\\mathrm{lat}$ (mm)", fontsize=11)

    arts = {}
    if cursor:
        arts["s_line"], = ax_s.plot([], [], color=C_BOT, lw=2.5, zorder=4)
        arts["s_dot"], = ax_s.plot([], [], "o", ms=9, color=C_BOT, mec="white", mew=2, zorder=5)
        arts["v_line"], = ax_v.plot([], [], color=C_BOT, lw=2.5, zorder=4)
        arts["v_dot"], = ax_v.plot([], [], "o", ms=9, color=C_BOT, mec="white", mew=2, zorder=5)
        arts["s_cur"] = ax_s.axvline(0, color=C_BOT, lw=1, alpha=0.6)
        arts["v_cur"] = ax_v.axvline(0, color=C_BOT, lw=1, alpha=0.6)
    return arts


# ----------------------------------------------------------------------------
# Per-run rendering
# ----------------------------------------------------------------------------
def render_run(jog, cl, bend, out_dir, exag, fps, make_video):
    arc = cl["arc"]
    hold = 1.0
    t_end = jog["t"][-1] + hold
    n_frames = int(np.ceil(t_end * fps)) + 1
    tt = np.linspace(0, t_end, n_frames)
    d_t = np.interp(tt, jog["t"], jog["d"])          # CNC distance (unclamped)
    y_t = np.interp(tt, jog["t"], jog["y"])          # machine Y
    s_bot = np.clip(d_t, 0, arc)                      # position on straw
    side_bot = np.interp(s_bot, cl["s"], cl["side"])
    along_bot = np.interp(s_bot, cl["s"], cl["along"])

    title = f"Robot position along straw centerline, feed rate {jog['speed']} mm/s"
    base = out_dir / f"jog_{jog['tag']}"

    # ---------- static figure (PNG) ----------
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(8, 6.4), sharex=True,
                                 gridspec_kw=dict(hspace=0.22))
    fig.patch.set_facecolor("white")
    time_plots(a1, a2, cl, jog, bend, tt, s_bot, side_bot)
    panel_label(a1, "(a)")
    panel_label(a2, "(b)")
    a2.set_xlim(0, jog["t"][-1] * 1.03)   # static figure: end at last sample
    fig.suptitle(title, fontsize=12.5, y=0.97)
    fig.savefig(base.with_suffix(".png"), dpi=300, bbox_inches="tight")
    plt.close(fig)

    if not make_video:
        return base.with_suffix(".png"), None

    # ---------- video ----------
    fig = plt.figure(figsize=(16, 9), dpi=120)
    fig.patch.set_facecolor("white")
    gs = fig.add_gridspec(2, 2, width_ratios=[1.3, 2.1], left=0.04, right=0.97,
                          top=0.89, bottom=0.08, wspace=0.18, hspace=0.32)
    ax_st = fig.add_subplot(gs[:, 0])
    ax_s = fig.add_subplot(gs[0, 1])
    ax_v = fig.add_subplot(gs[1, 1], sharex=ax_s)
    fig.suptitle(title, x=0.04, ha="left", fontsize=16, color=C_TEXT)

    # left: straw as seen in the photo, sideways exaggerated
    xd = cl["side"] * exag
    yd = cl["along"]
    r = STRAW_DIAMETER_MM / 2
    tube_edge, = ax_st.plot(xd, yd, color=C_STRAW_EDGE, zorder=1,
                            solid_capstyle="butt", solid_joinstyle="round")
    tube_fill, = ax_st.plot(xd, yd, color=C_STRAW, zorder=1.1,
                            solid_capstyle="butt", solid_joinstyle="round")
    bend_band = None
    if bend:
        m = (cl["s"] >= bend[0]) & (cl["s"] <= bend[1])
        bend_band, = ax_st.plot(xd[m], yd[m], color=C_BEND, alpha=0.22, zorder=1.2,
                                solid_capstyle="butt", solid_joinstyle="round")
    # arc-length ticks every 25 mm
    for sm in np.arange(25, arc, 25):
        xm = np.interp(sm, cl["s"], xd)
        ym = np.interp(sm, cl["s"], yd)
        ax_st.plot([xm - r - 1, xm - r - 4], [ym, ym], color=C_TEXT2, lw=1)
        ax_st.text(xm - r - 5, ym, f"{sm:.0f}", fontsize=9, color=C_TEXT2,
                   ha="right", va="center")
    ax_st.text(xd[0], yd[0] - 7, "Start, $s$ = 0", ha="center", va="top",
               fontsize=10.5, color=C_TEXT)
    ax_st.text(xd[-1], yd[-1] + 6, f"End, $s$ = {arc:.1f} mm", ha="center",
               va="bottom", fontsize=10.5, color=C_TEXT)
    ax_st.set_aspect("equal")
    xr = np.abs(xd).max() + r + 32
    ax_st.set_xlim(-xr, xr * 1.7)
    ax_st.set_ylim(yd[0] - 22, yd[-1] + 16)
    for sp in ax_st.spines.values():
        sp.set_visible(False)
    ax_st.tick_params(colors=C_TEXT, labelsize=10, top=False, right=False)
    ax_st.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v / exag:g}"))
    ax_st.set_xticks(np.arange(-10, 11, 10) * exag)
    ax_st.set_xlabel(f"Lateral position (mm), {exag:g}$\\times$ exaggerated",
                     fontsize=11)
    ax_st.set_yticks([])
    ax_st.text(0.0, 1.02, "(a)", transform=ax_st.transAxes, fontsize=13,
               fontweight="bold", va="bottom")
    ax_st.text(0.09, 1.02, "Straw centerline, top view (ticks: $s$ in mm)",
               transform=ax_st.transAxes, fontsize=11, va="bottom")
    covered, = ax_st.plot([], [], color=C_BOT, lw=3.5, zorder=3, solid_capstyle="round")
    bot, = ax_st.plot([], [], "o", ms=13, color=C_BOT, mec="white", mew=2.5, zorder=5)
    readout = ax_st.text(0.47, 0.47, "", transform=ax_st.transAxes, fontsize=11,
                         color=C_TEXT, va="top", ha="left", linespacing=1.5,
                         bbox=dict(boxstyle="square,pad=0.6", fc="white", ec="0.75", lw=0.8))
    past_lbl = ax_st.text(0.47, 0.50, "", transform=ax_st.transAxes, ha="left", va="bottom",
                          fontsize=10.5, color=C_PAST)

    # tube widths in points so the straw is drawn at its true diameter
    fig.canvas.draw()
    px_per_mm = (ax_st.transData.transform((0, STRAW_DIAMETER_MM))
                 - ax_st.transData.transform((0, 0)))[1] / STRAW_DIAMETER_MM
    pt_per_mm = px_per_mm * 72 / fig.dpi
    tube_edge.set_linewidth(STRAW_DIAMETER_MM * pt_per_mm + 2)
    tube_fill.set_linewidth(STRAW_DIAMETER_MM * pt_per_mm)
    if bend_band is not None:
        bend_band.set_linewidth(STRAW_DIAMETER_MM * pt_per_mm)

    arts = time_plots(ax_s, ax_v, cl, jog, bend, tt, s_bot, side_bot, cursor=True)
    panel_label(ax_s, "(b)")
    panel_label(ax_v, "(c)")
    ax_s.tick_params(labelbottom=False)

    def update(i):
        t = tt[i]
        k = s_bot[i]
        m = cl["s"] <= k
        covered.set_data(np.r_[xd[m], side_bot[i] * exag], np.r_[yd[m], along_bot[i]])
        bot.set_data([side_bot[i] * exag], [along_bot[i]])
        arts["s_line"].set_data(tt[: i + 1], d_t[: i + 1])
        arts["s_dot"].set_data([t], [d_t[i]])
        arts["v_line"].set_data(tt[: i + 1], side_bot[: i + 1])
        arts["v_dot"].set_data([t], [side_bot[i]])
        arts["s_cur"].set_xdata([t, t])
        arts["v_cur"].set_xdata([t, t])
        where = "straight"
        if bend and bend[0] <= k <= bend[1]:
            where = "curved"
        if d_t[i] > arc:
            where = "beyond straw end"
            past_lbl.set_text(f"Beyond straw end by {d_t[i] - arc:.1f} mm")
        else:
            past_lbl.set_text("")
        readout.set_text(
            f"$t$ = {t:.2f} s\n"
            f"$y_\\mathrm{{CNC}}$ = {y_t[i]:.2f} mm\n"
            f"$\\Delta y_\\mathrm{{CNC}}$ = {d_t[i]:.2f} mm\n"
            f"$s$ = {k:.2f} mm ({100 * k / arc:.0f}%)\n"
            f"$x_\\mathrm{{lat}}$ = {side_bot[i]:+.2f} mm\n"
            f"Region: {where}")
        return []

    anim = animation.FuncAnimation(fig, update, frames=n_frames, blit=False)
    mp4 = base.with_suffix(".mp4")
    anim.save(mp4, writer=animation.FFMpegWriter(fps=fps, bitrate=4000,
                                                 extra_args=["-pix_fmt", "yuv420p"]))
    plt.close(fig)
    return base.with_suffix(".png"), mp4


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("jogs", nargs="*", type=Path)
    ap.add_argument("--centerline", type=Path, default=DEFAULT_CENTERLINE)
    ap.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    ap.add_argument("--out", type=Path, default=HERE / "jog_viz")
    ap.add_argument("--exag", type=float, default=4.0)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--no-video", action="store_true")
    args = ap.parse_args()

    jogs = args.jogs or sorted(HERE.parent.glob("cnc_y_jog_*mmps_*.csv"))
    if not jogs:
        raise SystemExit("No jog CSVs found")
    args.out.mkdir(parents=True, exist_ok=True)

    cl = load_centerline(args.centerline, args.results)
    bend = bend_range(cl)
    print(f"Centerline: arc {cl['arc']:.2f} mm, chord {cl['chord']:.2f} mm, "
          f"{cl['mmpp']:.4f} mm/px, sideways {cl['side'].min():+.2f}..{cl['side'].max():+.2f} mm")
    if bend:
        print(f"Bendy section: {bend[0]:.1f}-{bend[1]:.1f} mm along straw from start tip")

    for p in jogs:
        jog = load_jog(p)
        png, mp4 = render_run(jog, cl, bend, args.out, args.exag, args.fps, not args.no_video)
        final = jog["d"][-1]
        print(f"{jog['name']}: final {final:.1f} mm "
              f"({'past tip by %.1f' % (final - cl['arc']) if final > cl['arc'] else 'on straw'}) "
              f"-> {png.name}" + (f", {mp4.name}" if mp4 else ""))


if __name__ == "__main__":
    main()
