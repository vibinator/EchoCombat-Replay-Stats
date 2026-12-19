//! The slow middle of a 2D heatmap (backend/heatmaps.py, _rasterise_arrays): paths -> how often each cell was passed.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::pymath::norm;

type Four = (f64, f64, f64, f64);

fn eight(bytes: &[u8], i: usize) -> [u8; 8] {
    bytes[i * 8..i * 8 + 8].try_into().expect("8 bytes")
}

/// Points in metres (`x`, `z`: float64) cut into paths of `lengths` (int64) -> int64 counts, one per cell, at
/// col * (last_row + 1) + row. Between two points of a path one is added every half cell, unless the step is a jump
/// (over `max_step` metres). The same arithmetic as _densify and cells_of, so the same cells. The rest is
/// heatmaps._geometry: `inside` = x_min, x_max, z_min, z_max, `image` = u_min, u_max, v_min, v_max.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn heat_cells<'py>(
    py: Python<'py>, x: &[u8], z: &[u8], lengths: &[u8], cell: f64, max_step: f64,
    inside: Four, swap: bool, image: Four, flip: (bool, bool), last: (i64, i64),
) -> PyResult<Bound<'py, PyBytes>> {
    let ((x_min, x_max, z_min, z_max), (u_min, u_max, v_min, v_max)) = (inside, image);
    let ((u_flip, v_flip), (last_col, last_row)) = (flip, last);
    let paths: Vec<usize> = (0..lengths.len() / 8).map(|i| i64::from_le_bytes(eight(lengths, i)).max(0) as usize).collect();
    if x.len() != z.len() || paths.iter().sum::<usize>() * 8 != x.len() || last_col < 0 || last_row < 0 || cell <= 0.0 {
        return Err(PyValueError::new_err("the paths and the points do not match"));
    }
    let counts = py.detach(|| {
        let rows = last_row + 1;
        let mut counts = vec![0i64; ((last_col + 1) * rows) as usize];
        let mut add = |x: f64, z: f64| {
            if !(x_min <= x && x <= x_max && z_min <= z && z <= z_max) {
                return;
            }
            let (u, v) = if swap { (z, x) } else { (x, z) };
            let col = ((if u_flip { u_max - u } else { u - u_min }) / cell) as i64;
            let row = ((if v_flip { v - v_min } else { v_max - v }) / cell) as i64;
            counts[(col.min(last_col) * rows + row.min(last_row)) as usize] += 1;
        };
        let at = |i: usize| (f64::from_le_bytes(eight(x, i)), f64::from_le_bytes(eight(z, i)));
        let half = cell / 2.0;
        let mut first = 0;
        for n in paths {
            for i in first..first + n {
                let (x, z) = at(i);
                if i > first {
                    let (from_x, from_z) = at(i - 1);
                    let (dx, dz) = (x - from_x, z - from_z);
                    let mut step = (dx * dx + dz * dz).sqrt();
                    let halves = step / half;
                    // where the last bit could change the number of points: math.hypot, as in Python
                    if (halves - halves.round()).abs() < 1e-6 || (step - max_step).abs() < 1e-6 {
                        step = norm([dx, dz, 0.0]);
                    }
                    if step <= max_step {
                        let points = ((step / half) as i64).max(1);
                        for j in 1..points {
                            let t = j as f64 / points as f64;
                            add(from_x + dx * t, from_z + dz * t);
                        }
                    }
                }
                add(x, z);
            }
            first += n;
        }
        counts
    });
    PyBytes::new_with(py, counts.len() * 8, |out| {
        for (to, n) in out.chunks_exact_mut(8).zip(&counts) {
            to.copy_from_slice(&n.to_le_bytes());
        }
        Ok(())
    })
}
