//! Shared Gyra palette, CPUI theme tokens, and primary work-area geometry
//! reused by both the native CPUI notification host and the standalone updater.

use cpui::{Color, Theme};

#[allow(dead_code)]
#[derive(Debug, Clone, Copy)]
pub struct GyraPalette {
    pub bg_window: Color,
    pub surface: Color,
    pub surface_hover: Color,
    pub muted: Color,
    pub border: Color,
    pub border_strong: Color,
    pub ink: Color,
    pub ink_muted: Color,
    pub ink_faint: Color,
    pub accent: Color,
    pub accent_hover: Color,
    pub accent_soft: Color,
    pub warning: Color,
    pub warning_soft: Color,
    pub danger: Color,
    pub danger_soft: Color,
    pub shadow: Color,
    pub track: Color,
}

impl GyraPalette {
    /// Default Gyra "crisp-green-soft" (宣纸松墨绿) palette.
    pub fn light() -> Self {
        Self {
            bg_window: Color::hex(0xEFECE4),
            surface: Color::hex(0xFAF8F3),
            surface_hover: Color::hex(0xF5F2EA),
            muted: Color::hex(0xF0ECE3),
            border: Color::hex(0xE3DED3),
            border_strong: Color::hex(0xCBC5B7),
            ink: Color::hex(0x1E2421),
            ink_muted: Color::hex(0x59635D),
            ink_faint: Color::hex(0x848E88),
            accent: Color::hex(0x1B5E47),
            accent_hover: Color::hex(0x144A37),
            accent_soft: Color::hex(0x1B5E47).alpha(0.10),
            warning: Color::hex(0xC47616),
            warning_soft: Color::hex(0xC47616).alpha(0.11),
            danger: Color::hex(0xC43E34),
            danger_soft: Color::hex(0xC43E34).alpha(0.11),
            shadow: Color::hex(0x16201B).alpha(0.14),
            track: Color::hex(0xE5E1D8),
        }
    }

    /// Gyra "dark-forest" (暗森林) palette.
    pub fn dark() -> Self {
        Self {
            bg_window: Color::hex(0x121715),
            surface: Color::hex(0x171E1B),
            surface_hover: Color::hex(0x1C2521),
            muted: Color::hex(0x1F2925),
            border: Color::hex(0x27342E),
            border_strong: Color::hex(0x384A42),
            ink: Color::hex(0xE8EDE9),
            ink_muted: Color::hex(0x9BA8A1),
            ink_faint: Color::hex(0x728078),
            accent: Color::hex(0x5EC29B),
            accent_hover: Color::hex(0x74D0AB),
            accent_soft: Color::hex(0x5EC29B).alpha(0.14),
            warning: Color::hex(0xE5A94C),
            warning_soft: Color::hex(0xE5A94C).alpha(0.15),
            danger: Color::hex(0xE06C62),
            danger_soft: Color::hex(0xE06C62).alpha(0.15),
            shadow: Color::hex(0x000000).alpha(0.42),
            track: Color::hex(0x24302B),
        }
    }

    pub fn for_dark(dark: bool) -> Self {
        if dark {
            Self::dark()
        } else {
            Self::light()
        }
    }
}

pub fn gyra_light_theme() -> Theme {
    let p = GyraPalette::light();
    Theme {
        background: p.bg_window,
        foreground: p.ink,
        surface: p.surface,
        muted: p.muted,
        muted_foreground: p.ink_muted,
        border: p.border,
        border_strong: p.border_strong,
        accent: p.accent,
        accent_hover: p.accent_hover,
        accent_active: Color::hex(0x0F3B2C),
        accent_foreground: Color::hex(0xFAF8F3),
        secondary: p.muted,
        secondary_foreground: p.ink,
        danger: p.danger,
        danger_hover: Color::hex(0xAB342B),
        danger_active: Color::hex(0x8F2B23),
        danger_foreground: Color::hex(0xFAF8F3),
        success: p.accent,
        success_foreground: Color::hex(0xFAF8F3),
        warning: p.warning,
        warning_foreground: Color::hex(0xFAF8F3),
        ring: p.accent.alpha(0.28),
        shadow: p.shadow,
        radius_sm: 6.0,
        radius: 8.0,
        radius_lg: 12.0,
        ..Theme::light()
    }
}

pub fn gyra_dark_theme() -> Theme {
    let p = GyraPalette::dark();
    Theme {
        background: p.bg_window,
        foreground: p.ink,
        surface: p.surface,
        muted: p.muted,
        muted_foreground: p.ink_muted,
        border: p.border,
        border_strong: p.border_strong,
        accent: p.accent,
        accent_hover: p.accent_hover,
        accent_active: Color::hex(0x47AB84),
        accent_foreground: Color::hex(0x101714),
        secondary: p.muted,
        secondary_foreground: p.ink,
        danger: p.danger,
        danger_hover: Color::hex(0xEA7F76),
        danger_active: Color::hex(0xC9584F),
        danger_foreground: Color::hex(0x171E1B),
        success: p.accent,
        success_foreground: Color::hex(0x101714),
        warning: p.warning,
        warning_foreground: Color::hex(0x1B160D),
        ring: p.accent.alpha(0.32),
        shadow: p.shadow,
        radius_sm: 6.0,
        radius: 8.0,
        radius_lg: 12.0,
        ..Theme::dark()
    }
}

/// Returns the primary monitor work area `(left, top, width, height)` in logical pixels
/// (excluding the taskbar on Windows).
#[cfg(windows)]
pub fn primary_work_area_logical() -> (f32, f32, f32, f32) {
    use windows_sys::Win32::Foundation::RECT;
    use windows_sys::Win32::UI::HiDpi::GetDpiForSystem;
    use windows_sys::Win32::UI::WindowsAndMessaging::{SPI_GETWORKAREA, SystemParametersInfoW};

    let mut rect = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    let ok = unsafe {
        SystemParametersInfoW(
            SPI_GETWORKAREA,
            0,
            (&mut rect as *mut RECT).cast(),
            0,
        )
    };
    if ok == 0 || rect.right <= rect.left || rect.bottom <= rect.top {
        return (0.0, 0.0, 1440.0, 860.0);
    }
    let dpi = unsafe { GetDpiForSystem() };
    let scale = if dpi >= 96 { dpi as f32 / 96.0 } else { 1.0 };
    (
        rect.left as f32 / scale,
        rect.top as f32 / scale,
        (rect.right - rect.left) as f32 / scale,
        (rect.bottom - rect.top) as f32 / scale,
    )
}

#[cfg(not(windows))]
pub fn primary_work_area_logical() -> (f32, f32, f32, f32) {
    (0.0, 0.0, 1440.0, 860.0)
}
