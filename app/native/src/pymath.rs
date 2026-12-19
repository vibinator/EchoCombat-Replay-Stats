//! Python's own arithmetic where it differs from the obvious Rust: the results must be the same to the last bit.

pub type V3 = [f64; 3];

/// The exact product as a high and a low part (Dekker / Veltkamp): what CPython's dl_mul gives.
fn mul(x: f64, y: f64) -> (f64, f64) {
    let split = |v: f64| {
        let t = v * 134217729.0; // 2^27 + 1
        let hi = t - (t - v);
        (hi, v - hi)
    };
    let (xh, xl) = split(x);
    let (yh, yl) = split(y);
    let z = x * y;
    (z, ((xh * yh - z) + xh * yl + xl * yh) + xl * yl)
}

fn fast_sum(a: f64, b: f64) -> (f64, f64) {
    let x = a + b;
    (x, (a - x) + b)
}

/// math.hypot(*v) / math.dist: CPython 3.12's vector_norm (Modules/mathmodule.c), more exact than sqrt(x*x + y*y + z*z).
pub fn norm(v: V3) -> f64 {
    let v = [v[0].abs(), v[1].abs(), v[2].abs()];
    let max = v[0].max(v[1]).max(v[2]);
    if max == 0.0 || !max.is_finite() {
        return max;
    }
    let exponent = ((max.to_bits() >> 52) & 0x7ff) as i64;
    if !(64..1983).contains(&exponent) {
        return (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt(); // never a position or a speed
    }
    let scale = f64::from_bits(((2045 - exponent) as u64) << 52); // 2^-e with max = m * 2^e, 0.5 <= m < 1 (frexp)
    let (mut csum, mut frac1, mut frac2) = (1.0, 0.0, 0.0);
    for x in v {
        let (hi, lo) = mul(x * scale, x * scale);
        let (s, e) = fast_sum(csum, hi);
        csum = s;
        frac1 += lo;
        frac2 += e;
    }
    let mut h = (csum - 1.0 + (frac1 + frac2)).sqrt();
    let (hi, lo) = mul(-h, h);
    let (s, e) = fast_sum(csum, hi);
    csum = s;
    frac1 += lo;
    frac2 += e;
    h += (csum - 1.0 + (frac1 + frac2)) / (2.0 * h);
    h / scale
}

pub fn dist(a: V3, b: V3) -> f64 {
    norm([a[0] - b[0], a[1] - b[1], a[2] - b[2]])
}

pub fn dist_sq(a: V3, b: V3) -> f64 {
    let (x, y, z) = (a[0] - b[0], a[1] - b[1], a[2] - b[2]);
    x * x + y * y + z * z
}

/// Python's round(x): halves go to the even number.
pub fn round(x: f64) -> f64 {
    x.round_ties_even()
}
