# Straw geometry data (m3bot CNC)

This data comes from `m3bot_CNC_straw_geometry`
(https://github.com/csjhuang-stanford/m3bot_CNC_straw_geometry). That folder
measures the 2D shape of a bent plastic straw from a top-down photo, using an
AprilTag of known size as the scale reference. This file may have been copied
somewhere else together with the CSV outputs, without the script itself.

## How the data was produced

`measure_straw.py`:

1. Finds the AprilTag (family 36h11, id 0) in the photo and sets the scale:
   mm per pixel = 76.8 mm (outer black square, measured with calipers) divided
   by the tag's edge length in pixels. This assumes the camera looks straight
   down and the tag lies flat in the same plane as the straw. One scale is used
   for the whole image.
2. Separates the straw from the background with an Otsu threshold (the tag is
   masked out) and keeps the largest blob.
3. Thins the straw down to its skeleton and takes the longest path through it
   as the centerline. Each end is extended out to the real tip, and the line is
   smoothed (Gaussian, sigma = 3 px) to remove pixel stair-steps.
4. Measures lengths, bend offsets and diameter from that centerline.

Limits:
- The data is **2D only** (the straw as it lies on the table). There is no
  height or z information.
- The scale is about 0.092 mm/px, so measurements are good to a few tenths of
  a mm.
- Diameter is the straw's width as seen from above, taken from how far the
  centerline is from the straw's edge in the image. The tapered ends (first
  and last 10% of the length) are left out.

## Output 1: `results.csv` (one row per measurement)

| Column | Meaning |
|---|---|
| `timestamp` | Run time, `YYYYMMDD_HHMMSS`. Also the start of that run's output file names |
| `source` | Input image file name |
| `tag_id`, `tag_mm` | AprilTag id, and its edge length in mm (76.8) |
| `tag_edge_px` | Tag edge length in pixels |
| `mm_per_px` | Scale (mm per pixel) |
| `tag_skew_pct` | How far the tag is from a perfect square, in %. Under ~2% means the camera was square to the table |
| `arc_length_mm` | Length measured along the curved centerline |
| `chord_length_mm` | Straight-line distance between the two tips |
| `tortuosity` | `arc_length_mm / chord_length_mm` (1.0 = perfectly straight) |
| `max_offset_pos_mm` / `max_offset_neg_mm` | Furthest the centerline bends to each side of the tip-to-tip line (same sign convention as `v_mm` below) |
| `max_abs_offset_mm` | The larger of those two, without the sign |
| `diameter_median_mm`, `diameter_min_mm`, `diameter_max_mm` | Straw width, ends excluded |
| `warnings` | Problems found during measurement, separated by `;` (empty means none) |
| `annotated_image` | File name of the photo with the measurements drawn on it (not copied here) |

Current contents: photo_2 and photo_3 are two photos of the **same straw**.
Each photo was measured twice (once at 15:29 and once at 16:06), with
identical results, so the rows are duplicates. Treat them as 2 measurements,
not 4. The two photos agree to within about 0.5 mm: arc length about 219.5 mm,
chord about 205.2 mm, bend offsets about +9.0 / −9.8 mm, diameter about
9.1–9.2 mm.

## Output 2: `<timestamp>_<source>_centerline.csv` (the straw's shape)

One row per point along the straw's centerline, ordered from one tip to the
other, with a point every 0.5 mm along the straw. The `timestamp` and `source`
in the file name link it to its row in `results.csv`.

| Column | Meaning |
|---|---|
| `index` | Point number, starting at 0 |
| `s_mm` | Distance along the centerline from the first tip (0 to the arc length) |
| `x_mm`, `y_mm` | **Tag frame.** Origin at the tag center, +x along the tag's top edge, +y toward the tag's top, viewed from above (y points up, right-handed). Gives where the straw sat relative to the tag. Only comparable between photos if the tag and straw were not moved |
| `u_mm`, `v_mm` | **Chord frame.** Origin at the first tip (`s_mm = 0`), +u points toward the last tip (so the last row has `v = 0` and `u =` chord length), +v is to the left of +u, viewed from above. `v_mm` is the signed bend offset, so its max and min equal `max_offset_pos_mm` and `max_offset_neg_mm`. This is the straw's shape on its own, independent of where it was placed; **use this frame to compare or reproduce the straw's shape** |
| `px`, `py` | The same point in pixel coordinates of the source image (x to the right, y down) |

Notes:
- Adding up the distances between consecutive points gives a length about
  0.05 mm shorter than `arc_length_mm`, because of the 0.5 mm point spacing.
- Which tip comes first depends on how the script traced the straw, not on
  anything physical. In photo_2 and photo_3 the first tip is the one at
  tag-frame y ≈ +88 mm, and the straw runs to y ≈ −117 mm at x ≈ 62–81 mm.
- To reverse the direction, flip the rows, recompute `s_mm` as
  `arc − s_mm`, and recompute u/v from the new first tip (`v` changes sign).

Files currently produced:
- `20261217_160601_photo_2_crop_centerline.csv`: 440 points
- `20261217_160605_photo_3_crop_centerline.csv`: 441 points
