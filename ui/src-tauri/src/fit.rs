// The size and place of the window when it opens (#1010): all of it inside the free part of its screen.
//
// Plain sums in physical pixels, no Tauri types, so the tests below also run alone:
// `rustc --edition 2021 --test src/fit.rs -o /tmp/fit && /tmp/fit`.

/// A title bar's height in scaled pixels, for when the system can't say yet (a GTK window that is still hidden).
const TITLE_BAR: f64 = 40.0;

/// The free part of a screen: no taskbar, dock or menu bar.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Area {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

/// What to give the window. `inner` is the page's size; `x` and `y` are the corner of the whole window.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Fit {
    pub inner: (u32, u32),
    pub min: (u32, u32),
    pub x: i32,
    pub y: i32,
}

/// `want` and `min` are page sizes in scaled pixels (tauri.conf.json), `frame` is what the border, title bar and
/// menu bar add to the page. The window is centred, and never larger than `area`: on a screen smaller than `min`,
/// the smallest size shrinks too.
pub fn fit(area: Area, scale: f64, want: (f64, f64), min: (f64, f64), frame: (u32, u32)) -> Fit {
    let px = |v: f64| (v * scale).round() as u32;
    let frame = (frame.0, if frame.1 == 0 { px(TITLE_BAR) } else { frame.1 });
    let room = (area.width.saturating_sub(frame.0).max(1), area.height.saturating_sub(frame.1).max(1));
    let inner = (px(want.0).min(room.0), px(want.1).min(room.1));
    let gap = |area: u32, window: u32| (area.saturating_sub(window) / 2) as i32;
    Fit {
        inner,
        min: (px(min.0).min(inner.0), px(min.1).min(inner.1)),
        x: area.x + gap(area.width, inner.0 + frame.0),
        y: area.y + gap(area.height, inner.1 + frame.1),
    }
}

#[cfg(test)]
mod tests {
    use super::{fit, Area, Fit};

    const WANT: (f64, f64) = (1400.0, 900.0);
    const MIN: (f64, f64) = (640.0, 480.0);

    /// A Windows screen with the taskbar (48 scaled pixels) at the bottom, and a Windows 11 window's frame: 8 pixels
    /// of border on three sides, a 31 pixel title bar and a 20 pixel menu bar.
    fn windows(width: u32, height: u32, scale: f64) -> (Area, f64, (u32, u32)) {
        let px = |v: f64| (v * scale).round() as u32;
        (Area { x: 0, y: 0, width, height: height - px(48.0) }, scale, (px(16.0), px(59.0)))
    }

    /// Fits 1400x900 and checks that the whole window is inside the free area.
    fn inside((area, scale, frame): (Area, f64, (u32, u32))) -> Fit {
        let f = fit(area, scale, WANT, MIN, frame);
        let (right, bottom) = (f.x + (f.inner.0 + frame.0) as i32, f.y + (f.inner.1 + frame.1) as i32);
        assert!(f.x >= area.x && f.y >= area.y, "{:?} starts outside {:?}", f, area);
        assert!(right <= area.x + area.width as i32, "{:?} is {} wide, too wide for {:?}", f, right - f.x, area);
        assert!(bottom <= area.y + area.height as i32, "{:?} is {} high, too high for {:?}", f, bottom - f.y, area);
        assert!(f.min.0 <= f.inner.0 && f.min.1 <= f.inner.1, "{:?}", f);
        f
    }

    #[test]
    fn a_1440x900_screen_at_100_percent() {
        assert_eq!(inside(windows(1440, 900, 1.0)), Fit { inner: (1400, 793), min: (640, 480), x: 12, y: 0 });
    }

    #[test]
    fn a_1920x1080_screen_at_125_percent() {
        // 1400x757 scaled
        assert_eq!(inside(windows(1920, 1080, 1.25)), Fit { inner: (1750, 946), min: (800, 600), x: 75, y: 0 });
    }

    #[test]
    fn a_1920x1080_screen_at_150_percent() {
        // 1264x613 scaled: narrower than 1400 too
        assert_eq!(inside(windows(1920, 1080, 1.5)), Fit { inner: (1896, 919), min: (960, 720), x: 0, y: 0 });
    }

    #[test]
    fn a_large_screen_gets_1400x900_in_the_middle() {
        let f = inside(windows(2560, 1440, 1.0));
        assert_eq!((f.inner, f.x, f.y), ((1400, 900), 572, 216));
        assert_eq!(inside(windows(3840, 2160, 2.0)).inner.0, 2800); // 1920 wide scaled
        assert_eq!(inside(windows(3840, 2160, 1.5)).inner, (2100, 1350));
    }

    #[test]
    fn a_screen_left_of_and_below_the_first_one() {
        let area = Area { x: -1280, y: 200, width: 1280, height: 984 };
        assert_eq!(inside((area, 1.0, (0, 28))), Fit { inner: (1280, 900), min: (640, 480), x: -1280, y: 228 });
    }

    #[test]
    fn a_screen_smaller_than_the_smallest_size() {
        let f = inside((Area { x: 0, y: 0, width: 600, height: 400 }, 1.0, (16, 59)));
        assert_eq!(f, Fit { inner: (584, 341), min: (584, 341), x: 0, y: 0 });
        // an area the frame alone fills: no panic, and still a size the system takes
        assert_eq!(fit(Area { x: 5, y: 6, width: 10, height: 10 }, 1.0, WANT, MIN, (16, 59)).inner, (1, 1));
    }

    #[test]
    fn an_unknown_frame_leaves_room_for_a_title_bar() {
        let f = fit(Area { x: 0, y: 0, width: 1366, height: 768 }, 1.0, WANT, MIN, (0, 0));
        assert_eq!(f.inner, (1366, 728));
    }
}
