# Infinity Lip Trimming

At each end, [`sample_lip_landmarks`](../generators/src/SplintFinishing.py#L13) sections the original aligned inner and outer shells at the cut plane. It uses a low-Z seam and +X-facing winding, then samples two lateral points and a midpoint through the wall. Wall fractions run from bore (`0.0`) to exterior (`1.0`). Degrees refer to the curve parameter domain, not physical angles or arc length.

| Design and phase | Midpoint parameter | Lateral shell (offset) | Midpoint wall fraction | Cutter at each end |
| --- | ---: | --- | ---: | --- |
| Extend2, 10: upper | 180 degrees | Inner (+/-74 degrees) | 0.6 | Lofted frustum |
| Extend2, 11: lower | 0 degrees | Outer (+/-74 degrees) | 0.4 | Extruded annular sector |
| Flex2, 11: comfort | 0 degrees | Inner (+/-74 degrees) | 0.5 | Lofted frustum |

Extend2 applies the upper cuts first. Its lower cutter extrudes a sector whose inner arc passes through all three landmarks; it does not use clipping panels. The shared subtraction helper requires each cut to remove material and leave a single closed body. The phase previews show the landmarks and cutters for inspection.