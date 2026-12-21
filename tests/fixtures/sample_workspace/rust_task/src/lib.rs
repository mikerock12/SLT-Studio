pub fn usable_ccu(balance: f64, reserve: f64, margin: f64) -> f64 {
    let raw = balance - reserve - margin;
    if raw > 0.0 { raw } else { 0.0 }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn respects_reserve_floor() {
        assert!((usable_ccu(100.0, 20.0, 0.5) - 79.5).abs() < 1e-6);
        assert_eq!(usable_ccu(19.0, 20.0, 0.5), 0.0);
    }
}
