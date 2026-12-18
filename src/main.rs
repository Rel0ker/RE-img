#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::{
    borrow::Cow,
    fs,
    path::{Path, PathBuf},
    sync::{
        mpsc::{self, Receiver, Sender},
        Arc, Mutex, OnceLock,
    },
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

mod upload;

use arboard::{Clipboard, ImageData};
use eframe::egui::{
    self, Color32, CornerRadius, Pos2, Rect, Stroke, StrokeKind, TextureHandle, Vec2,
};
use image::{ImageBuffer, Rgba, RgbaImage};
use serde::{Deserialize, Serialize};
use upload::{ImageHost, UploadedLink};
use windows_sys::Win32::{
    Foundation::{GetLastError, ERROR_ALREADY_EXISTS, HWND, POINT, RECT},
    Graphics::Gdi::{
        BitBlt, CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC,
        GetMonitorInfoW, MonitorFromPoint, ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER,
        BI_RGB, DIB_RGB_COLORS, MONITORINFO, SRCCOPY,
    },
    System::{
        DataExchange::GetClipboardSequenceNumber, LibraryLoader::GetModuleHandleW,
        Threading::CreateMutexW,
    },
    UI::{
        Input::KeyboardAndMouse::{
            keybd_event, GetAsyncKeyState, RegisterHotKey, UnregisterHotKey, MOD_ALT, MOD_CONTROL,
            MOD_NOREPEAT, MOD_SHIFT, MOD_WIN,
        },
        Shell::{
            Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
        },
        WindowsAndMessaging::{
            AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu,
            DispatchMessageW, GetCursorPos, GetForegroundWindow, GetMessageW, GetSystemMetrics,
            GetWindow, GetWindowRect, GetWindowThreadProcessId, IsIconic, IsWindowVisible,
            LoadImageW, PeekMessageW, PostMessageW, RegisterClassW, SetForegroundWindow,
            SetWindowPos, TrackPopupMenu, TranslateMessage, GW_HWNDNEXT, HWND_TOPMOST, IMAGE_ICON,
            LR_DEFAULTSIZE, LR_LOADFROMFILE, MF_STRING, MSG, PM_REMOVE, SM_CXVIRTUALSCREEN,
            SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SWP_NOACTIVATE,
            TPM_BOTTOMALIGN, TPM_LEFTALIGN, TPM_RETURNCMD, WM_APP, WM_HOTKEY, WM_LBUTTONUP,
            WM_NULL, WM_RBUTTONUP, WNDCLASSW,
        },
    },
};

const WINDOW_TITLE: &str = "RE:img";
const OVERLAY_TITLE: &str = "RE:img — захват";
const BG: Color32 = Color32::from_gray(23);
const CARD: Color32 = Color32::from_gray(32);
const CARD_ALT: Color32 = Color32::from_gray(44);
const FG: Color32 = Color32::from_gray(246);
const MUTED: Color32 = Color32::from_gray(171);
const ACCENT: Color32 = Color32::from_rgb(255, 143, 57);
const OUTLINE: Color32 = Color32::from_gray(65);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default)]
struct Settings {
    folder: String,
    history_limit: usize,
    autostart: bool,
    hotkey_primary: String,
    hotkey_secondary: String,
    image_host: String,
    upload_fallback: Option<bool>,
}

impl Default for Settings {
    fn default() -> Self {
        let pictures = std::env::var("USERPROFILE")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("."));
        Self {
            folder: pictures
                .join("Pictures")
                .join("Скриншоты")
                .to_string_lossy()
                .to_string(),
            history_limit: 10,
            autostart: true,
            hotkey_primary: "Ctrl + Alt + S".into(),
            hotkey_secondary: "Ctrl + Shift + X".into(),
            image_host: ImageHost::GoRe.label().into(),
            upload_fallback: None,
        }
    }
}

impl Settings {
    fn use_upload_fallback(&self) -> bool {
        self.upload_fallback.unwrap_or(true)
    }
}

#[derive(Clone)]
struct Shot {
    path: PathBuf,
    texture: TextureHandle,
    size: [usize; 2],
    link: Option<url::Url>,
}

type History = Vec<(PathBuf, RgbaImage, Option<url::Url>)>;

#[derive(Clone, Copy, PartialEq, Eq)]
enum CaptureMode {
    Area,
    Screen,
    App,
}

struct Overlay {
    image: RgbaImage,
    tiles: Vec<(Rect, TextureHandle)>,
    virtual_origin: [i32; 2],
    app_rect: Option<Rect>,
    active_monitor: RECT,
    positioned: bool,
    selection: Option<Rect>,
    drag_start: Option<Pos2>,
    mode: CaptureMode,
    action: Option<CaptureAction>,
    cancelled: bool,
    can_link: bool,
}

enum WorkerMessage {
    Hotkey,
    TrayCapture(CaptureMode, Option<Rect>),
    TrayNative,
    UploadProgress(u8, String),
    DismissUpload(Arc<Mutex<UploadNotice>>),
    BrowserFailed(String),
    NativeImage(RgbaImage),
    NativeCancelled,
    ShowMain,
    Exit,
    TrayReady(bool),
    HotkeyStatus(Result<(), String>),
    SettingsApplied(Settings, Result<(), String>),
    History(u64, History),
    CaptureResult(
        Result<(RgbaImage, [i32; 2]), String>,
        CaptureMode,
        Option<Rect>,
        RECT,
    ),
    OverlayFinished,
    ImageFinished(CaptureAction, Result<ImageOutcome, String>),
}
#[derive(Clone, Copy, PartialEq, Eq)]
enum CaptureAction {
    Save,
    Copy,
    Link,
}

enum UploadNotice {
    Running {
        percent: u8,
        message: String,
    },
    Ready {
        url: String,
        expires: Instant,
        copied: bool,
        browser_failed: bool,
    },
    Failed {
        message: String,
    },
}

enum ImageOutcome {
    Local(String),
    Shared(UploadedLink, Option<String>),
}

enum HotkeyCommand {
    Listen(bool),
    Apply(Settings, PathBuf),
}

struct ReimgApp {
    settings: Settings,
    settings_path: PathBuf,
    history_dir: PathBuf,
    shots: Vec<Shot>,
    overlay: Option<Arc<Mutex<Overlay>>>,
    receiver: Receiver<WorkerMessage>,
    sender: Sender<WorkerMessage>,
    status: String,
    draft: Option<Settings>,
    settings_error: String,
    editing_hotkey: Option<usize>,
    applying_settings: bool,
    uploading: bool,
    upload_monitor: Option<RECT>,
    upload_notice: Option<Arc<Mutex<UploadNotice>>>,
    selected_tab: usize,
    capture_pending: bool,
    restore_main: bool,
    main_visible: bool,
    tray_ready: bool,
    hotkeys: Sender<HotkeyCommand>,
    history_version: u64,
    should_exit: bool,
    native_image: Option<RgbaImage>,
    native_pending: bool,
}

fn app_data_dir() -> PathBuf {
    PathBuf::from(std::env::var("LOCALAPPDATA").unwrap_or_else(|_| ".".into())).join("REimg")
}

impl ReimgApp {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let mut visuals = egui::Visuals::dark();
        visuals.panel_fill = BG;
        visuals.window_fill = CARD;
        visuals.extreme_bg_color = Color32::from_gray(19);
        visuals.faint_bg_color = CARD_ALT;
        visuals.widgets.noninteractive.bg_fill = CARD;
        visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, FG);
        visuals.widgets.inactive.bg_fill = CARD_ALT;
        visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, FG);
        visuals.widgets.hovered.bg_fill = OUTLINE;
        visuals.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, FG);
        visuals.widgets.active.bg_fill = ACCENT;
        visuals.widgets.active.fg_stroke = Stroke::new(1.0_f32, FG);
        visuals.selection.bg_fill = ACCENT;
        visuals.selection.stroke = Stroke::new(1.0_f32, FG);
        cc.egui_ctx.set_visuals(visuals);
        cc.egui_ctx.style_mut(|style| {
            style.spacing.item_spacing = Vec2::new(10.0, 10.0);
            style.spacing.interact_size.y = 40.0;
            style.spacing.button_padding = Vec2::new(13.0, 6.0);
            style.spacing.icon_width = 18.0;
            style.spacing.icon_width_inner = 12.0;
            style.spacing.scroll.bar_width = 8.0;
            for (id, size) in [
                (egui::TextStyle::Body, 15.0),
                (egui::TextStyle::Button, 15.0),
                (egui::TextStyle::Small, 12.0),
            ] {
                style
                    .text_styles
                    .insert(id, egui::FontId::proportional(size));
            }
            style.visuals.widgets.inactive.weak_bg_fill = CARD_ALT;
            style.visuals.widgets.hovered.weak_bg_fill = OUTLINE;
            style.visuals.widgets.active.weak_bg_fill = ACCENT;
            for widget in [
                &mut style.visuals.widgets.inactive,
                &mut style.visuals.widgets.hovered,
                &mut style.visuals.widgets.active,
            ] {
                widget.corner_radius = CornerRadius::same(10);
            }
        });
        let root = app_data_dir();
        let settings_path = root.join("settings.json");
        let mut settings: Settings = fs::read(&settings_path)
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default();
        settings.history_limit = settings.history_limit.clamp(1, 20);
        let _ = APP_CONTEXT.set(cc.egui_ctx.clone());
        let (sender, receiver) = mpsc::channel();
        let hotkeys = start_hotkeys(sender.clone(), settings.clone());
        start_tray(sender.clone());
        let mut app = Self {
            settings,
            settings_path,
            history_dir: root.join("history"),
            shots: Vec::new(),
            overlay: None,
            receiver,
            sender,
            status: "Готово к снимку".into(),
            draft: None,
            settings_error: String::new(),
            editing_hotkey: None,
            applying_settings: false,
            uploading: false,
            upload_monitor: None,
            upload_notice: None,
            selected_tab: 0,
            capture_pending: false,
            restore_main: true,
            main_visible: true,
            tray_ready: false,
            hotkeys,
            history_version: 0,
            should_exit: false,
            native_image: None,
            native_pending: false,
        };
        let enabled = app.settings.autostart;
        if !cfg!(debug_assertions) {
            thread::spawn(move || {
                let _ = set_autostart(enabled);
            });
        }
        app.reload_history();
        app
    }

    fn reload_history(&mut self) {
        self.history_version += 1;
        let version = self.history_version;
        let (dir, limit, sender) = (
            self.history_dir.clone(),
            self.settings.history_limit,
            self.sender.clone(),
        );
        thread::spawn(move || {
            let history = history_paths(&dir)
                .into_iter()
                .take(limit)
                .filter_map(|path| {
                    let image = image::open(&path).ok()?.thumbnail(440, 290).to_rgba8();
                    let link = history_link(&path);
                    Some((path, image, link))
                })
                .collect();
            notify(&sender, WorkerMessage::History(version, history));
        });
    }

    fn show_main(&mut self, ctx: &egui::Context) {
        self.main_visible = true;
        cloak_main(false);
        ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
        ctx.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
        ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
    }

    fn begin_capture(&mut self, ctx: &egui::Context, mode: CaptureMode) {
        self.begin_capture_with_target(ctx, mode, foreground_rect());
    }

    fn begin_capture_with_target(
        &mut self,
        ctx: &egui::Context,
        mode: CaptureMode,
        target: Option<Rect>,
    ) {
        if self.overlay.is_some()
            || self.capture_pending
            || self.native_pending
            || self.applying_settings
        {
            return;
        }
        self.stop_listening();
        let monitor = active_monitor_bounds();
        self.restore_main =
            self.main_visible && !ctx.input(|i| i.viewport().minimized.unwrap_or(false));
        self.capture_pending = true;
        cloak_main(true);
        let delay = if self.restore_main || self.upload_notice.is_some() {
            90
        } else {
            30
        };
        let sender = self.sender.clone();
        thread::spawn(move || {
            thread::sleep(Duration::from_millis(delay));
            let monitor = monitor.or_else(active_monitor_bounds).unwrap_or_default();
            notify(
                &sender,
                WorkerMessage::CaptureResult(capture_virtual_screen(), mode, target, monitor),
            );
        });
    }

    fn start_native_capture(&mut self) {
        if self.native_pending || self.capture_pending || self.overlay.is_some() {
            return;
        }
        self.native_pending = true;
        self.native_image = None;
        cloak_main(true);
        let sender = self.sender.clone();
        unsafe {
            let sequence = GetClipboardSequenceNumber();
            thread::spawn(move || {
                thread::sleep(Duration::from_millis(150));
                keybd_event(0x5B, 0, 0, 0);
                keybd_event(0x10, 0, 0, 0);
                keybd_event(0x53, 0, 0, 0);
                keybd_event(0x53, 0, 0x0002, 0);
                keybd_event(0x10, 0, 0x0002, 0);
                keybd_event(0x5B, 0, 0x0002, 0);
                let start = Instant::now();
                while start.elapsed() < Duration::from_secs(90) {
                    if GetClipboardSequenceNumber() != sequence {
                        if let Ok(mut clipboard) = Clipboard::new() {
                            if let Ok(data) = clipboard.get_image() {
                                if let Some(image) = RgbaImage::from_raw(
                                    data.width as u32,
                                    data.height as u32,
                                    data.bytes.into_owned(),
                                ) {
                                    notify(&sender, WorkerMessage::NativeImage(image));
                                    return;
                                }
                            }
                        }
                    }
                    if GetAsyncKeyState(0x1B) < 0 {
                        break;
                    }
                    thread::sleep(Duration::from_millis(120));
                }
                notify(&sender, WorkerMessage::NativeCancelled);
            });
        }
    }

    fn take_capture(
        &mut self,
        ctx: &egui::Context,
        image: RgbaImage,
        origin: [i32; 2],
        mode: CaptureMode,
        app_rect: Option<Rect>,
        monitor: RECT,
    ) {
        let bounds = image_bounds(&image);
        let screen = local_monitor(monitor, origin).intersect(bounds);
        let target = app_rect
            .map(|r| {
                (r.translate(-Vec2::new(origin[0] as f32, origin[1] as f32))).intersect(bounds)
            })
            .filter(Rect::is_positive);
        let mode = if mode == CaptureMode::App && target.is_none() {
            CaptureMode::Area
        } else {
            mode
        };
        let selection = match mode {
            CaptureMode::Screen => Some(if screen.is_positive() { screen } else { bounds }),
            CaptureMode::App => target,
            CaptureMode::Area => None,
        };
        let limit = ctx.input(|i| i.max_texture_side).clamp(256, 4096) as u32;
        let mut tiles = Vec::new();
        for top in (0..image.height()).step_by(limit as usize) {
            for left in (0..image.width()).step_by(limit as usize) {
                let width = limit.min(image.width() - left);
                let height = limit.min(image.height() - top);
                let pixels = image::imageops::crop_imm(&image, left, top, width, height).to_image();
                let texture = ctx.load_texture(
                    "capture",
                    egui::ColorImage::from_rgba_unmultiplied(
                        [width as usize, height as usize],
                        pixels.as_raw(),
                    ),
                    egui::TextureOptions::NEAREST,
                );
                tiles.push((
                    Rect::from_min_size(
                        Pos2::new(left as f32, top as f32),
                        Vec2::new(width as f32, height as f32),
                    ),
                    texture,
                ));
            }
        }
        self.overlay = Some(Arc::new(Mutex::new(Overlay {
            image,
            tiles,
            virtual_origin: origin,
            app_rect: target,
            active_monitor: monitor,
            positioned: false,
            selection,
            drag_start: None,
            mode,
            action: None,
            cancelled: false,
            can_link: !self.uploading,
        })));
    }

    fn perform_action(&mut self, image: RgbaImage, action: CaptureAction, selection: Option<Rect>) {
        if action == CaptureAction::Link {
            if self.uploading {
                return;
            }
            self.uploading = true;
            self.main_visible = false;
            cloak_main(true);
            if let Some(ctx) = APP_CONTEXT.get() {
                ctx.send_viewport_cmd_to(
                    egui::ViewportId::ROOT,
                    egui::ViewportCommand::Visible(false),
                );
            }
            self.upload_monitor = active_monitor_bounds();
            self.upload_notice = Some(Arc::new(Mutex::new(UploadNotice::Running {
                percent: 0,
                message: "Подготавливаем снимок".into(),
            })));
            self.status = "Загружаю изображение…".into();
        }
        let settings = self.settings.clone();
        let history_dir = self.history_dir.clone();
        let sender = self.sender.clone();
        thread::spawn(move || {
            let result = match selection {
                Some(rect) => crop_selection(&image, rect)
                    .ok_or_else(|| "Выделенная область пуста.".to_owned()),
                None => Ok(image),
            }
            .and_then(|image| process_image(image, action, &settings, &history_dir, &sender));
            notify(&sender, WorkerMessage::ImageFinished(action, result));
        });
    }

    fn stop_listening(&mut self) {
        if self.editing_hotkey.take().is_some() {
            let _ = self.hotkeys.send(HotkeyCommand::Listen(false));
        }
    }

    fn close_settings(&mut self) {
        self.stop_listening();
        self.draft = None;
        self.settings_error.clear();
    }

    fn settings_ui(&mut self, ui: &mut egui::Ui) {
        let Some(mut draft) = self.draft.take() else {
            return;
        };
        let ctx = ui.ctx().clone();
        let was_editing = self.editing_hotkey.is_some();
        if let Some(index) = self.editing_hotkey {
            if ctx.input(|i| i.key_pressed(egui::Key::Escape)) {
                self.stop_listening();
            } else if let Some(combo) = read_hotkey(&ctx) {
                if parse_hotkey(&combo) == Some((MOD_WIN | MOD_SHIFT | MOD_NOREPEAT, b'S' as u32)) {
                    self.settings_error = "Win + Shift + S используется Windows.".into();
                } else {
                    if index == 0 {
                        draft.hotkey_primary = combo;
                    } else {
                        draft.hotkey_secondary = combo;
                    }
                    self.settings_error.clear();
                    self.stop_listening();
                }
            }
        }
        let mut close = false;
        let mut apply = false;
        ui.add_enabled_ui(!self.applying_settings, |ui| {
            ui.horizontal(|ui| {
                for (index, label) in ["Основное", "Сервисы"].into_iter().enumerate() {
                    if ui.add_sized([138.0, 42.0], button(label, self.selected_tab == index)).clicked() {
                        self.stop_listening();
                        self.selected_tab = index;
                    }
                }
            });
            ui.add_space(6.0);
            if self.selected_tab == 0 {
                card(ui, |ui| {
                    heading(ui, "Горячие клавиши");
                    let mut clear_secondary = false;
                    for (index, label, value) in [(0, "Основное", &draft.hotkey_primary), (1, "Запасное", &draft.hotkey_secondary)] {
                        ui.horizontal(|ui| {
                            ui.add_sized([110.0, 42.0], egui::Label::new(label));
                            let listening = self.editing_hotkey == Some(index);
                            let name = if listening { "Нажмите сочетание…" } else if value.is_empty() { "Не задано" } else { value };
                            let clear_width = 112.0;
                            let width = ui.available_width() - clear_width - ui.spacing().item_spacing.x;
                            if ui.add_sized([width, 42.0], button(name, listening)).clicked() {
                                self.editing_hotkey = Some(index);
                                let _ = self.hotkeys.send(HotkeyCommand::Listen(true));
                            }
                            if index == 1 && ui.add_enabled(!value.is_empty(), button("Очистить", false).min_size(Vec2::new(clear_width, 42.0))).clicked() {
                                clear_secondary = true;
                            }
                        });
                    }
                    if clear_secondary {
                        self.stop_listening();
                        draft.hotkey_secondary.clear();
                    }
                    ui.label(egui::RichText::new("Выберите поле и нажмите сочетание. Esc отменяет ввод.").color(MUTED));
                });
                card(ui, |ui| {
                    ui.horizontal(|ui| {
                        ui.label("Сколько снимков показывать");
                        ui.add(egui::DragValue::new(&mut draft.history_limit).range(1..=20));
                    });
                    ui.checkbox(&mut draft.autostart, "Запускать вместе с Windows");
                });
                card(ui, |ui| {
                    heading(ui, "Папка скриншотов");
                    ui.add_sized([ui.available_width(), 42.0], egui::TextEdit::singleline(&mut draft.folder).margin(Vec2::new(12.0, 9.0)));
                    if ui.add(button("Открыть папку", false)).clicked() {
                        if let Err(error) = open_folder(&draft.folder) { self.settings_error = error; }
                    }
                });
            } else {
                card(ui, |ui| {
                    heading(ui, "Резервный хостинг изображений");
                    let preferred = ImageHost::from_label(&draft.image_host);
                    let display_name = if preferred == ImageHost::GoRe { "Автоматически" } else { preferred.label() };
                    ui.label(egui::RichText::new("Сначала go-re.ru, затем зеркало p.go-re.ru.").color(MUTED));
                    egui::ComboBox::from_id_salt("image-host").width(300.0).selected_text(display_name).show_ui(ui, |ui| {
                        for provider in ImageHost::ALL {
                            let host = provider.label();
                            let selected = preferred == provider;
                            let label = if provider == ImageHost::GoRe { "Автоматически" } else { host };
                            if ui.add_sized([300.0, 40.0], button(label, selected)).clicked() {
                                draft.image_host = host.into();
                                ui.close_menu();
                            }
                        }
                    });
                    let mut fallback = draft.use_upload_fallback();
                    if ui.checkbox(&mut fallback, "При сбое пробовать сторонние хостинги").changed() {
                        draft.upload_fallback = Some(fallback);
                    }
                    if fallback {
                        ui.label(egui::RichText::new("После go-re.ru и зеркала: выбранный сервис, затем ImgLink, Catbox и Litterbox. Ссылки Litterbox действуют 72 часа.").color(MUTED));
                    }
                    ui.label(egui::RichText::new("Для короткой ссылки: go-re.ru, p.go-re.ru, is.gd, clck.ru. Если сокращение недоступно, откроется прямая ссылка.").color(MUTED));
                });
            }

            if !self.settings_error.is_empty() {
                ui.label(egui::RichText::new(&self.settings_error).color(Color32::from_rgb(255, 171, 157)));
            }
            ui.add_space(4.0);
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                apply = ui.add_sized([148.0, 44.0], button("Сохранить", true)).clicked();
                close = ui.add_sized([112.0, 44.0], button("Отмена", false)).clicked();
            });
        });
        if close
            || !was_editing
                && ctx.input(|i| i.key_pressed(egui::Key::Escape))
                && !self.applying_settings
        {
            self.close_settings();
            return;
        }
        if apply {
            self.stop_listening();
            draft.folder = draft.folder.trim().to_owned();
            self.settings_error = validate_settings(&draft).err().unwrap_or_default();
            if self.settings_error.is_empty() {
                self.applying_settings = self
                    .hotkeys
                    .send(HotkeyCommand::Apply(
                        draft.clone(),
                        self.settings_path.clone(),
                    ))
                    .is_ok();
                if !self.applying_settings {
                    self.settings_error = "Не удалось применить настройки.".into();
                }
            }
        }
        self.draft = Some(draft);
    }

    fn overlay_ui(&mut self, ctx: &egui::Context) {
        let Some(shared) = self.overlay.as_ref().cloned() else {
            return;
        };
        let (origin, size) = {
            let overlay = shared.lock().unwrap();
            (overlay.virtual_origin, image_bounds(&overlay.image).size())
        };
        let ppp = ctx.pixels_per_point();
        let builder = egui::ViewportBuilder::default()
            .with_title(OVERLAY_TITLE)
            .with_position([origin[0] as f32 / ppp, origin[1] as f32 / ppp])
            .with_inner_size(size / ppp)
            .with_clamp_size_to_monitor_size(false)
            .with_decorations(false)
            .with_always_on_top()
            .with_taskbar(false)
            .with_resizable(false);
        let sender = self.sender.clone();
        ctx.show_viewport_deferred(
            egui::ViewportId::from_hash_of(OVERLAY_TITLE),
            builder,
            move |overlay_ctx, _| {
                let mut overlay = shared.lock().unwrap();
                if overlay.action.is_some() || overlay.cancelled {
                    return;
                }
                if !overlay.positioned {
                    overlay.positioned = place_overlay(origin, size);
                    if !overlay.positioned {
                        overlay_ctx.request_repaint_after(Duration::from_millis(25));
                    }
                }
                if overlay_ctx
                    .input(|i| i.key_pressed(egui::Key::Escape) || i.viewport().close_requested())
                {
                    overlay.cancelled = true;
                    overlay_ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
                    notify(&sender, WorkerMessage::OverlayFinished);
                    return;
                }
                egui::CentralPanel::default()
                    .frame(egui::Frame::new().fill(BG))
                    .show(overlay_ctx, |ui| {
                        let area = ui.max_rect();
                        let bounds = image_bounds(&overlay.image);
                        let scale = area.size() / bounds.size();
                        if scale.x <= 0.0 || scale.y <= 0.0 {
                            return;
                        }
                        let to_points = |rect: Rect| {
                            Rect::from_min_max(
                                area.min + rect.min.to_vec2() * scale,
                                area.min + rect.max.to_vec2() * scale,
                            )
                        };
                        let monitor =
                            local_monitor(overlay.active_monitor, origin).intersect(bounds);
                        let monitor = if monitor.is_positive() {
                            monitor
                        } else {
                            bounds
                        };
                        let screen = to_points(monitor);
                        let work = local_monitor(
                            monitor_work_area(overlay.active_monitor)
                                .unwrap_or(overlay.active_monitor),
                            origin,
                        )
                        .intersect(monitor);
                        let work = if work.is_positive() {
                            to_points(work)
                        } else {
                            screen
                        };
                        let bar_width = (work.width() - 24.0).clamp(170.0, 886.0);
                        let stack = bar_width < 740.0;
                        let bar_height = if stack { 116.0 } else { 70.0 };
                        let toolbar = Rect::from_min_size(
                            Pos2::new(
                                work.center().x - bar_width / 2.0,
                                work.bottom() - bar_height - 14.0,
                            ),
                            Vec2::new(bar_width, bar_height),
                        );
                        overlay_ctx.input(|input| {
                            let pos = input.pointer.interact_pos();
                            if input.pointer.primary_pressed() {
                                if let Some(pos) = pos.filter(|p| !toolbar.contains(*p)) {
                                    let pixel = ((pos - area.min) / scale)
                                        .to_pos2()
                                        .clamp(bounds.min, bounds.max);
                                    overlay.drag_start = Some(pixel);
                                    overlay.mode = CaptureMode::Area;
                                    overlay.selection = None;
                                }
                            }
                            if let (Some(start), Some(pos)) = (overlay.drag_start, pos) {
                                let end = ((pos - area.min) / scale)
                                    .to_pos2()
                                    .clamp(bounds.min, bounds.max);
                                let rect = Rect::from_two_pos(start, end);
                                overlay.selection =
                                    (rect.width() >= 2.0 && rect.height() >= 2.0).then_some(rect);
                            }
                            if input.pointer.primary_released() {
                                overlay.drag_start = None;
                            }
                        });
                        let selected = overlay.selection.filter(Rect::is_positive);
                        let uv = Rect::from_min_max(Pos2::ZERO, Pos2::new(1.0, 1.0));
                        for (tile, texture) in &overlay.tiles {
                            let dest = to_points(*tile);
                            ui.painter()
                                .image(texture.id(), dest, uv, Color32::from_gray(138));
                            if let Some(active) = selected {
                                let clip = active.intersect(*tile);
                                if clip.is_positive() {
                                    ui.painter().with_clip_rect(to_points(clip)).image(
                                        texture.id(),
                                        dest,
                                        uv,
                                        Color32::WHITE,
                                    );
                                }
                            }
                        }
                        if let Some(selection) = selected {
                            ui.painter().rect_stroke(
                                to_points(selection),
                                13,
                                Stroke::new(2.5_f32, Color32::WHITE),
                                StrokeKind::Inside,
                            );
                        }

                        egui::Area::new(egui::Id::new("capture-actions"))
                            .fixed_pos(toolbar.min)
                            .constrain(false)
                            .show(overlay_ctx, |ui| {
                                egui::Frame::new()
                                    .fill(BG)
                                    .stroke(Stroke::new(1.0_f32, CARD_ALT))
                                    .corner_radius(16)
                                    .inner_margin(10)
                                    .show(ui, |ui| {
                                        ui.set_width(bar_width - 22.0);
                                        let modes = |ui: &mut egui::Ui, overlay: &mut Overlay| {
                                            let w = (ui.available_width()
                                                - 2.0 * ui.spacing().item_spacing.x)
                                                / 3.0;
                                            for (label, mode) in [
                                                ("Экран", CaptureMode::Screen),
                                                ("Приложение", CaptureMode::App),
                                                ("Область", CaptureMode::Area),
                                            ] {
                                                let enabled = mode != CaptureMode::App
                                                    || overlay.app_rect.is_some();
                                                let response = ui.add_enabled(
                                                    enabled,
                                                    button(label, overlay.mode == mode)
                                                        .min_size(Vec2::new(w, 44.0)),
                                                );
                                                if response.clicked() {
                                                    overlay.mode = mode;
                                                    overlay.selection = match mode {
                                                        CaptureMode::Screen => Some(monitor),
                                                        CaptureMode::App => overlay.app_rect,
                                                        CaptureMode::Area => None,
                                                    };
                                                }
                                            }
                                        };
                                        let actions = |ui: &mut egui::Ui, overlay: &mut Overlay| {
                                            if let Some(action) = action_buttons(
                                                ui,
                                                overlay.selection.is_some(),
                                                overlay.can_link,
                                            ) {
                                                overlay.action = Some(action);
                                            }
                                        };
                                        if stack {
                                            ui.horizontal(|ui| modes(ui, &mut overlay));
                                            ui.horizontal(|ui| actions(ui, &mut overlay));
                                        } else {
                                            ui.horizontal(|ui| {
                                                ui.allocate_ui_with_layout(
                                                    Vec2::new(300.0, 44.0),
                                                    egui::Layout::left_to_right(
                                                        egui::Align::Center,
                                                    ),
                                                    |ui| modes(ui, &mut overlay),
                                                );
                                                ui.separator();
                                                actions(ui, &mut overlay);
                                            });
                                        }
                                    });
                            });
                    });
                if overlay.action.is_some() {
                    // Hide this native viewport on the click frame, before the root starts the upload.
                    overlay_ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
                    notify(&sender, WorkerMessage::OverlayFinished);
                }
            },
        );
    }

    fn finish_overlay(&mut self, ctx: &egui::Context) {
        let Some(shared) = self.overlay.take() else {
            return;
        };
        let mut overlay = shared.lock().unwrap();
        if overlay.action != Some(CaptureAction::Link) {
            if self.restore_main {
                self.show_main(ctx);
            } else {
                cloak_main(false);
            }
        }
        if let Some((action, rect)) = overlay.action.zip(overlay.selection) {
            self.perform_action(std::mem::take(&mut overlay.image), action, Some(rect));
            if action == CaptureAction::Link {
                self.upload_monitor = Some(overlay.active_monitor);
            }
        }
    }

    fn home_ui(&mut self, ui: &mut egui::Ui) {
        let ctx = ui.ctx().clone();
        ui.label(egui::RichText::new("Новый снимок").size(30.0).strong());
        ui.add_space(6.0);
        card(ui, |ui| {
            ui.horizontal(|ui| {
                heading(ui, "Выделение RE:img");
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    ui.label(egui::RichText::new(&self.settings.hotkey_primary).color(ACCENT));
                });
            });
            if ui
                .add_sized(
                    [ui.available_width(), 50.0],
                    button("Выделить область", true),
                )
                .clicked()
            {
                self.begin_capture(&ctx, CaptureMode::Area);
            }
        });
        card(ui, |ui| {
            heading(ui, "Быстрые режимы");
            ui.columns(3, |cols| {
                for (column, label, mode) in [
                    (0, "Весь экран", Some(CaptureMode::Screen)),
                    (1, "Активное окно", Some(CaptureMode::App)),
                    (2, "Выделение Windows", None),
                ] {
                    let ui = &mut cols[column];
                    if ui
                        .add_sized([ui.available_width(), 44.0], button(label, false))
                        .clicked()
                    {
                        if let Some(mode) = mode {
                            self.begin_capture(&ctx, mode);
                        } else {
                            self.start_native_capture();
                        }
                    }
                }
            });
        });
        if self.native_image.is_some() {
            card(ui, |ui| {
                heading(ui, "Системный снимок готов");
                ui.horizontal(|ui| {
                    if let Some(action) = action_buttons(ui, true, !self.uploading) {
                        if let Some(image) = self.native_image.take() {
                            self.perform_action(image, action, None);
                        }
                    }
                });
            });
        }
        card(ui, |ui| {
            ui.horizontal(|ui| {
                heading(ui, "Последние снимки");
                ui.label(
                    egui::RichText::new(format!(
                        "{} / {}",
                        self.shots.len(),
                        self.settings.history_limit
                    ))
                    .color(MUTED),
                );
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui.add(button("Открыть папку", false)).clicked() {
                        if let Err(error) = open_folder(&self.settings.folder) {
                            self.status = error;
                        }
                    }
                });
            });
            if self.shots.is_empty() {
                ui.label(egui::RichText::new("Сохранённых снимков пока нет").color(MUTED));
            } else {
                egui::ScrollArea::horizontal()
                    .id_salt("shots")
                    .auto_shrink([false, true])
                    .show(ui, |ui| {
                        ui.horizontal_top(|ui| {
                            for shot in &self.shots {
                                ui.vertical(|ui| {
                                    let (rect, response) = ui.allocate_exact_size(
                                        Vec2::new(212.0, 144.0),
                                        egui::Sense::click(),
                                    );
                                    let hovered = response.hovered();
                                    ui.painter().rect_filled(
                                        rect,
                                        12,
                                        if hovered { OUTLINE } else { CARD_ALT },
                                    );
                                    let area = rect.shrink(5.0);
                                    let dimensions =
                                        Vec2::new(shot.size[0] as f32, shot.size[1] as f32);
                                    let scale = (area.width() / dimensions.x)
                                        .min(area.height() / dimensions.y);
                                    let dest =
                                        Rect::from_center_size(area.center(), dimensions * scale);
                                    ui.painter().image(
                                        shot.texture.id(),
                                        dest,
                                        Rect::from_min_max(Pos2::ZERO, Pos2::new(1.0, 1.0)),
                                        Color32::WHITE,
                                    );
                                    if response.on_hover_text("Открыть снимок").clicked()
                                    {
                                        if let Err(error) = open_path(&shot.path) {
                                            self.status = error;
                                        }
                                    }
                                    if let Some(link) = &shot.link {
                                        let (row, _) = ui.allocate_exact_size(
                                            Vec2::new(rect.width(), 34.0),
                                            egui::Sense::hover(),
                                        );
                                        let row = row.shrink2(Vec2::new(5.0, 0.0));
                                        let gap = 6.0;
                                        let split = row.right() - gap - 108.0;
                                        let domain_rect = Rect::from_min_max(
                                            row.min,
                                            Pos2::new(split, row.bottom()),
                                        );
                                        let copy_rect = Rect::from_min_max(
                                            Pos2::new(split + gap, row.top()),
                                            row.max,
                                        );
                                        {
                                            let mut ui =
                                                ui.new_child(egui::UiBuilder::new().max_rect(row));
                                            ui.set_clip_rect(ui.clip_rect().intersect(row));
                                            ui.spacing_mut().interact_size.y = row.height();
                                            ui.spacing_mut().button_padding = Vec2::new(7.0, 4.0);
                                            let host = link.host_str().unwrap_or("Ссылка");
                                            let label = egui::RichText::new(host).color(ACCENT);
                                            if ui
                                                .put(
                                                    domain_rect,
                                                    egui::Button::new(label).truncate(),
                                                )
                                                .on_hover_text(link.as_str())
                                                .clicked()
                                            {
                                                if let Err(error) = open_url_default(link.as_str())
                                                {
                                                    self.status = format!(
                                                        "Не удалось открыть ссылку: {error}"
                                                    );
                                                }
                                            }
                                            if ui
                                                .put(
                                                    copy_rect,
                                                    egui::Button::new(
                                                        egui::RichText::new("Копировать")
                                                            .size(14.0),
                                                    )
                                                    .truncate(),
                                                )
                                                .on_hover_text("Скопировать ссылку")
                                                .clicked()
                                            {
                                                self.status = match Clipboard::new().and_then(
                                                    |mut clipboard| {
                                                        clipboard.set_text(link.as_str())
                                                    },
                                                ) {
                                                    Ok(()) => "Ссылка скопирована".into(),
                                                    Err(error) => format!(
                                                        "Не удалось скопировать ссылку: {error}"
                                                    ),
                                                };
                                            }
                                        }
                                    }
                                });
                            }
                        });
                    });
            }
        });
    }
}

impl eframe::App for ReimgApp {
    fn clear_color(&self, _visuals: &egui::Visuals) -> [f32; 4] {
        [0.0; 4]
    }

    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        if ctx.input(|i| i.viewport().close_requested()) && !self.should_exit && self.tray_ready {
            ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
            ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
            self.main_visible = false;
            self.stop_listening();
        }
        while let Ok(message) = self.receiver.try_recv() {
            match message {
                WorkerMessage::Hotkey if self.editing_hotkey.is_none() => {
                    self.begin_capture(ctx, CaptureMode::Area)
                }
                WorkerMessage::Hotkey => {}
                WorkerMessage::TrayCapture(mode, target) => {
                    self.begin_capture_with_target(ctx, mode, target)
                }
                WorkerMessage::TrayNative => self.start_native_capture(),
                WorkerMessage::UploadProgress(percent, message) => {
                    if self.uploading {
                        if let Some(notice) = &self.upload_notice {
                            *notice.lock().unwrap() = UploadNotice::Running { percent, message };
                        }
                    }
                }
                WorkerMessage::DismissUpload(notice) => {
                    if self
                        .upload_notice
                        .as_ref()
                        .is_some_and(|active| Arc::ptr_eq(active, &notice))
                    {
                        self.upload_notice = None;
                    }
                }
                WorkerMessage::BrowserFailed(url) => {
                    if let Some(notice) = &self.upload_notice {
                        if let UploadNotice::Ready {
                            url: current,
                            browser_failed,
                            ..
                        } = &mut *notice.lock().unwrap()
                        {
                            if *current == url {
                                *browser_failed = true;
                            }
                        }
                    }
                }
                WorkerMessage::NativeImage(image) => {
                    self.native_pending = false;
                    self.native_image = Some(image);
                    self.status = "Системный снимок готов".into();
                    self.close_settings();
                    self.show_main(ctx);
                }
                WorkerMessage::NativeCancelled => {
                    self.native_pending = false;
                    self.status = "Захват Windows завершён без снимка".into();
                    self.show_main(ctx);
                }
                WorkerMessage::ShowMain
                    if !self.capture_pending && self.overlay.is_none() && !self.native_pending =>
                {
                    self.show_main(ctx)
                }
                WorkerMessage::ShowMain => {}
                WorkerMessage::Exit => {
                    self.should_exit = true;
                    ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                }
                WorkerMessage::TrayReady(ready) => self.tray_ready = ready,
                WorkerMessage::HotkeyStatus(result) => {
                    if let Err(error) = result {
                        self.status = error;
                    }
                }
                WorkerMessage::SettingsApplied(settings, result) => {
                    self.applying_settings = false;
                    match result {
                        Ok(()) => {
                            self.settings = settings;
                            self.close_settings();
                            self.reload_history();
                            self.status = "Настройки сохранены".into();
                        }
                        Err(error) => self.settings_error = error,
                    }
                }
                WorkerMessage::History(version, shots) if version == self.history_version => {
                    self.shots = shots
                        .into_iter()
                        .map(|(path, image, link)| {
                            let size = [image.width() as usize, image.height() as usize];
                            let texture = ctx.load_texture(
                                path.to_string_lossy(),
                                egui::ColorImage::from_rgba_unmultiplied(size, image.as_raw()),
                                Default::default(),
                            );
                            Shot {
                                path,
                                texture,
                                size,
                                link,
                            }
                        })
                        .collect();
                }
                WorkerMessage::History(_, _) => {}
                WorkerMessage::CaptureResult(result, mode, target, monitor) => {
                    self.capture_pending = false;
                    match result {
                        Ok((image, origin)) => {
                            self.take_capture(ctx, image, origin, mode, target, monitor)
                        }
                        Err(error) => {
                            self.status = format!("Захват не удался: {error}");
                            if self.restore_main {
                                self.show_main(ctx);
                            } else {
                                cloak_main(false);
                            }
                        }
                    }
                }
                WorkerMessage::OverlayFinished => self.finish_overlay(ctx),
                WorkerMessage::ImageFinished(action, result) => {
                    if action == CaptureAction::Link {
                        self.uploading = false;
                        if let Some(notice) = &self.upload_notice {
                            *notice.lock().unwrap() = match &result {
                                Ok(ImageOutcome::Shared(link, _)) => UploadNotice::Ready {
                                    url: link.url.clone(),
                                    expires: Instant::now() + Duration::from_secs(60),
                                    copied: false,
                                    browser_failed: false,
                                },
                                Err(error) => UploadNotice::Failed {
                                    message: error.clone(),
                                },
                                _ => UploadNotice::Failed {
                                    message: "Не удалось создать ссылку".into(),
                                },
                            };
                        }
                    }
                    self.status = match result {
                        Ok(ImageOutcome::Local(status)) => status,
                        Ok(ImageOutcome::Shared(link, history_error)) => {
                            let url = link.url;
                            let mut status =
                                format!("Ссылка готова · {} · {url}", link.host.label());
                            let sender = self.sender.clone();
                            let browser_url = url.clone();
                            thread::spawn(move || {
                                if open_url_default(&browser_url).is_err() {
                                    notify(&sender, WorkerMessage::BrowserFailed(browser_url));
                                }
                            });
                            if let Some(error) = history_error {
                                status
                                    .push_str(&format!(" · Ссылка не записана в историю: {error}"));
                            }
                            status
                        }
                        Err(error) => error,
                    };
                    self.reload_history();
                }
            }
        }

        ctx.layer_painter(egui::LayerId::background()).rect(
            ctx.screen_rect(),
            18,
            BG,
            Stroke::new(1.0_f32, OUTLINE),
            StrokeKind::Inside,
        );
        egui::TopBottomPanel::top("title")
            .frame(egui::Frame::new().inner_margin(egui::Margin::symmetric(20, 12)))
            .show(ctx, |ui| {
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui
                        .add_sized([44.0, 40.0], button("×", false))
                        .on_hover_text("Закрыть в трей")
                        .clicked()
                    {
                        ctx.send_viewport_cmd(egui::ViewportCommand::Close);
                    }
                    if ui
                        .add_sized([44.0, 40.0], button("−", false))
                        .on_hover_text("Свернуть")
                        .clicked()
                    {
                        self.stop_listening();
                        ctx.send_viewport_cmd(egui::ViewportCommand::Minimized(true));
                    }
                    if self.draft.is_none()
                        && ui
                            .add_sized([130.0, 40.0], button("Настройки", false))
                            .clicked()
                    {
                        self.draft = Some(self.settings.clone());
                        self.selected_tab = 0;
                    }
                    let (rect, title) = ui.allocate_exact_size(
                        Vec2::new(ui.available_width(), 40.0),
                        egui::Sense::drag(),
                    );
                    let label = if self.draft.is_some() {
                        "Настройки"
                    } else {
                        WINDOW_TITLE
                    };
                    ui.painter().text(
                        rect.left_center(),
                        egui::Align2::LEFT_CENTER,
                        label,
                        egui::FontId::proportional(22.0),
                        FG,
                    );
                    if title.drag_started() {
                        ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                    }
                });
            });
        egui::TopBottomPanel::bottom("status")
            .frame(egui::Frame::new().inner_margin(egui::Margin::symmetric(20, 9)))
            .show(ctx, |ui| {
                ui.add(egui::Label::new(egui::RichText::new(&self.status).color(MUTED)).truncate())
                    .on_hover_text(&self.status);
                if self.uploading {
                    ui.spinner();
                }
            });
        let page = if self.draft.is_some() {
            "settings"
        } else {
            "home"
        };
        egui::CentralPanel::default()
            .frame(egui::Frame::new().inner_margin(egui::Margin::symmetric(20, 10)))
            .show(ctx, |ui| {
                egui::ScrollArea::vertical()
                    .id_salt(page)
                    .auto_shrink([false, false])
                    .show(ui, |ui| {
                        if self.draft.is_some() {
                            self.settings_ui(ui);
                        } else {
                            self.home_ui(ui);
                        }
                    });
            });
        if self.overlay.is_some() {
            self.overlay_ui(ctx);
        }
        if let Some(notice) = self.upload_notice.clone() {
            if matches!(&*notice.lock().unwrap(), UploadNotice::Ready { expires, .. } if Instant::now() >= *expires)
            {
                self.upload_notice = None;
            } else if self.overlay.is_none() && !self.capture_pending && !self.native_pending {
                upload_progress(ctx, self.upload_monitor, notice, self.sender.clone());
            }
        }
    }
}

fn button(label: &str, primary: bool) -> egui::Button<'_> {
    let mut button =
        egui::Button::new(egui::RichText::new(label).color(if primary { BG } else { FG }))
            .corner_radius(10)
            .min_size(Vec2::new(0.0, 40.0));
    if primary {
        button = button.fill(ACCENT);
    }
    button
}

fn card(ui: &mut egui::Ui, content: impl FnOnce(&mut egui::Ui)) {
    egui::Frame::new()
        .fill(CARD)
        .corner_radius(15)
        .inner_margin(16)
        .show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            content(ui);
        });
}

fn heading(ui: &mut egui::Ui, title: &str) {
    ui.label(egui::RichText::new(title).size(18.0).strong());
}

fn action_buttons(ui: &mut egui::Ui, enabled: bool, can_link: bool) -> Option<CaptureAction> {
    let width = ((ui.available_width() - 2.0 * ui.spacing().item_spacing.x) / 3.0).max(0.0);
    let mut result = None;
    for (label, action) in [
        ("В файл", CaptureAction::Save),
        ("В буфер", CaptureAction::Copy),
        ("В буфер + ссылка", CaptureAction::Link),
    ] {
        let link = action == CaptureAction::Link;
        if ui
            .add_enabled(
                enabled && (!link || can_link),
                button(label, link).min_size(Vec2::new(width, 44.0)),
            )
            .clicked()
        {
            result = Some(action);
        }
    }
    result
}

fn image_bounds(image: &RgbaImage) -> Rect {
    Rect::from_min_size(
        Pos2::ZERO,
        Vec2::new(image.width() as f32, image.height() as f32),
    )
}

fn local_monitor(monitor: RECT, origin: [i32; 2]) -> Rect {
    Rect::from_min_max(
        Pos2::new(
            (monitor.left - origin[0]) as f32,
            (monitor.top - origin[1]) as f32,
        ),
        Pos2::new(
            (monitor.right - origin[0]) as f32,
            (monitor.bottom - origin[1]) as f32,
        ),
    )
}

fn crop_selection(image: &RgbaImage, rect: Rect) -> Option<RgbaImage> {
    let rect = rect.intersect(image_bounds(image));
    if !rect.is_positive() {
        return None;
    }
    let left = rect.left().floor() as u32;
    let top = rect.top().floor() as u32;
    let right = rect.right().ceil() as u32;
    let bottom = rect.bottom().ceil() as u32;
    Some(image::imageops::crop_imm(image, left, top, right - left, bottom - top).to_image())
}

const UPLOAD_TITLE: &str = "RE:img — загрузка";

fn taskbar_bounds(monitor: Option<RECT>) -> Option<RECT> {
    if let Some(monitor) = monitor {
        if let Some(work) = monitor_work_area(monitor) {
            if monitor.bottom - work.bottom >= 24 {
                return Some(RECT {
                    left: monitor.left,
                    top: work.bottom,
                    right: monitor.right,
                    bottom: monitor.bottom,
                });
            }
        }
    }
    use windows_sys::Win32::UI::WindowsAndMessaging::FindWindowW;
    unsafe {
        let bar = FindWindowW(wide("Shell_TrayWnd").as_ptr(), std::ptr::null());
        let mut rect = RECT::default();
        if !bar.is_null()
            && GetWindowRect(bar, &mut rect) != 0
            && rect.right - rect.left > rect.bottom - rect.top
        {
            return Some(rect);
        }
    }
    let monitor = monitor.or_else(active_monitor_bounds)?;
    Some(RECT {
        top: monitor.bottom - 48,
        ..monitor
    })
}

const UPLOAD_CORNER_RADIUS: f32 = 9.0;

fn shape_upload_window(ctx: &egui::Context, bar: RECT, width: f32, ppp: f32) {
    use windows_sys::Win32::Graphics::Gdi::{CreateRoundRectRgn, SetWindowRgn};
    let hwnd = window_for(UPLOAD_TITLE);
    if hwnd.is_null() {
        return;
    }
    unsafe {
        let mut actual = RECT::default();
        if GetWindowRect(hwnd, &mut actual) == 0 {
            return;
        }
        let target_width = (width * ppp).round() as i32;
        let target_height = bar.bottom - bar.top;
        if actual.left != bar.left
            || actual.top != bar.top
            || actual.right - actual.left != target_width
            || actual.bottom - actual.top != target_height
        {
            if SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                bar.left,
                bar.top,
                target_width,
                target_height,
                SWP_NOACTIVATE,
            ) == 0
            {
                return;
            }
        }

        // Clip the actual Win32 window. Some drivers discard the alpha of the secondary
        // OpenGL surface, which otherwise produces a black rectangle behind the card.
        let diameter = (2.0 * UPLOAD_CORNER_RADIUS * ppp).round() as i32;
        let shape = (hwnd as usize, target_width, target_height, diameter);
        let id = egui::Id::new("upload-window-shape");
        if ctx.data_mut(|d| d.get_temp::<(usize, i32, i32, i32)>(id)) == Some(shape) {
            return;
        }
        let region = CreateRoundRectRgn(
            0,
            0,
            target_width + 1,
            target_height + 1,
            diameter,
            diameter,
        );
        if !region.is_null() {
            if SetWindowRgn(hwnd, region, 1) == 0 {
                DeleteObject(region);
            } else {
                // A successful SetWindowRgn transfers ownership of the region to Windows.
                ctx.data_mut(|d| d.insert_temp(id, shape));
            }
        }
    }
}

fn upload_close_button(ui: &mut egui::Ui, rect: Rect) -> bool {
    let response = ui
        .interact(rect, egui::Id::new("upload-close"), egui::Sense::click())
        .on_hover_text("Закрыть");
    if response.hovered() {
        ui.painter().rect_filled(rect, 6, OUTLINE);
    }
    let center = rect.center();
    let size = 4.5;
    let stroke = Stroke::new(1.5_f32, if response.hovered() { FG } else { MUTED });
    ui.painter().line_segment(
        [
            center + Vec2::new(-size, -size),
            center + Vec2::new(size, size),
        ],
        stroke,
    );
    ui.painter().line_segment(
        [
            center + Vec2::new(-size, size),
            center + Vec2::new(size, -size),
        ],
        stroke,
    );
    response.clicked()
}

fn upload_progress(
    ctx: &egui::Context,
    monitor: Option<RECT>,
    notice: Arc<Mutex<UploadNotice>>,
    sender: Sender<WorkerMessage>,
) {
    let Some(bar) = taskbar_bounds(monitor) else {
        return;
    };
    let ppp = ctx.pixels_per_point();
    let height = ((bar.bottom - bar.top) as f32 / ppp).max(28.0);
    let width = 392.0_f32.min((bar.right - bar.left) as f32 / ppp);
    ctx.show_viewport_deferred(
        egui::ViewportId::from_hash_of(UPLOAD_TITLE),
        egui::ViewportBuilder::default()
            .with_title(UPLOAD_TITLE)
            .with_position([bar.left as f32 / ppp, bar.top as f32 / ppp])
            .with_inner_size([width, height])
            .with_decorations(false)
            .with_clamp_size_to_monitor_size(false)
            .with_transparent(true)
            .with_always_on_top()
            .with_active(false)
            .with_taskbar(false)
            .with_resizable(false),
        move |ctx, _| {
            shape_upload_window(ctx, bar, width, ppp);
            let mut state = notice.lock().unwrap();
            let expired = matches!(&*state, UploadNotice::Ready { expires, .. } if Instant::now() >= *expires);
            if expired || ctx.input(|i| i.viewport().close_requested()) {
                ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
                notify(&sender, WorkerMessage::DismissUpload(notice.clone()));
                return;
            }
            let mut dismiss = false;
            egui::CentralPanel::default().frame(egui::Frame::new().fill(CARD)).show(ctx, |ui| {
                let rect = ui.max_rect();
                ui.painter().rect_stroke(rect, UPLOAD_CORNER_RADIUS as u8, Stroke::new(1.0_f32, OUTLINE), StrokeKind::Inside);
                let body = rect.shrink2(Vec2::new(12.0, 5.0));
                let gap = 8.0;
                let close_size = body.height().min(28.0);
                let close_rect = Rect::from_center_size(Pos2::new(body.right() - close_size / 2.0, body.center().y), Vec2::splat(close_size));
                let label_to = |right: f32| Rect::from_min_max(body.min, Pos2::new(right, body.bottom()));
                ui.spacing_mut().interact_size.y = body.height();
                ui.spacing_mut().button_padding = Vec2::new(8.0, 3.0);
                match &mut *state {
                    UploadNotice::Running { percent, message } => {
                        let percent_rect = Rect::from_min_max(Pos2::new(body.right() - 52.0, body.top()), body.max);
                        ui.put(label_to(percent_rect.left() - gap), egui::Label::new(egui::RichText::new(message.as_str()).size(13.0).color(FG)).truncate());
                        ui.put(percent_rect, egui::Label::new(egui::RichText::new(format!("{percent}%")).size(15.0).strong().color(ACCENT)));
                        let track = Rect::from_min_max(rect.left_bottom() + Vec2::new(8.0, -4.0), rect.right_bottom() + Vec2::new(-8.0, -2.0));
                        ui.painter().rect_filled(track, 1, CARD_ALT);
                        let progress = Rect::from_min_size(track.min, Vec2::new(track.width() * f32::from(*percent) / 100.0, track.height()));
                        ui.painter().rect_filled(progress, 1, ACCENT);
                    }
                    UploadNotice::Ready { url, copied, browser_failed, .. } => {
                        let copy_rect = Rect::from_center_size(
                            Pos2::new(close_rect.left() - gap - 57.0, body.center().y),
                            Vec2::new(114.0, (body.height() - 4.0).max(18.0)),
                        );
                        let text = if *browser_failed { "100% · Ссылка готова" } else { "100% · Загружено" };
                        ui.put(label_to(copy_rect.left() - gap), egui::Label::new(egui::RichText::new(text).size(13.0).color(ACCENT)).truncate())
                            .on_hover_text(if *browser_failed { "Браузер не открылся. Скопируйте ссылку." } else { url.as_str() });
                        let label = if *copied { "Скопировано" } else { "Копировать" };
                        ui.spacing_mut().interact_size.y = copy_rect.height();
                        if ui.put(copy_rect, egui::Button::new(egui::RichText::new(label).size(12.0).color(BG)).fill(ACCENT).corner_radius(6).truncate()).on_hover_text(url.as_str()).clicked() {
                            *copied = Clipboard::new().and_then(|mut clipboard| clipboard.set_text(url.as_str())).is_ok();
                        }
                        dismiss = upload_close_button(ui, close_rect);
                    }
                    UploadNotice::Failed { message } => {
                        ui.put(label_to(close_rect.left() - gap), egui::Label::new(egui::RichText::new("Не удалось загрузить").color(Color32::from_rgb(255,171,157))).truncate()).on_hover_text(message.as_str());
                        dismiss = upload_close_button(ui, close_rect);
                    }
                }
            });
            if dismiss {
                ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
                notify(&sender, WorkerMessage::DismissUpload(notice.clone()));
            }
            ctx.request_repaint_after(Duration::from_millis(250));
        },
    );
}

fn timestamp() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
}

fn capture_virtual_screen() -> Result<(RgbaImage, [i32; 2]), String> {
    unsafe {
        let x = GetSystemMetrics(SM_XVIRTUALSCREEN);
        let y = GetSystemMetrics(SM_YVIRTUALSCREEN);
        let width = GetSystemMetrics(SM_CXVIRTUALSCREEN);
        let height = GetSystemMetrics(SM_CYVIRTUALSCREEN);
        if width <= 0 || height <= 0 {
            return Err("не удалось определить размер рабочего стола".into());
        }
        let source = GetDC(std::ptr::null_mut());
        if source.is_null() {
            return Err("GetDC вернул пустой дескриптор".into());
        }
        let memory = CreateCompatibleDC(source);
        let mut info: BITMAPINFO = std::mem::zeroed();
        info.bmiHeader = BITMAPINFOHEADER {
            biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: width,
            biHeight: -height,
            biPlanes: 1,
            biBitCount: 32,
            biCompression: BI_RGB,
            ..std::mem::zeroed()
        };
        let mut pixels = std::ptr::null_mut();
        let bitmap = CreateDIBSection(
            source,
            &info,
            DIB_RGB_COLORS,
            &mut pixels,
            std::ptr::null_mut(),
            0,
        );
        if memory.is_null() || bitmap.is_null() || pixels.is_null() {
            if !bitmap.is_null() {
                DeleteObject(bitmap);
            }
            if !memory.is_null() {
                DeleteDC(memory);
            }
            ReleaseDC(std::ptr::null_mut(), source);
            return Err("не удалось создать буфер изображения".into());
        }
        let previous = SelectObject(memory, bitmap);
        let copied = BitBlt(
            memory,
            0,
            0,
            width,
            height,
            source,
            x,
            y,
            SRCCOPY | 0x40000000,
        ) != 0;
        let mut raw = vec![0u8; width as usize * height as usize * 4];
        if copied {
            std::ptr::copy_nonoverlapping(pixels.cast::<u8>(), raw.as_mut_ptr(), raw.len());
        }
        SelectObject(memory, previous);
        DeleteObject(bitmap);
        DeleteDC(memory);
        ReleaseDC(std::ptr::null_mut(), source);
        if !copied {
            return Err("BitBlt не смог прочитать рабочий стол".into());
        }
        for pixel in raw.chunks_exact_mut(4) {
            pixel.swap(0, 2);
            pixel[3] = 255;
        }
        let image = ImageBuffer::<Rgba<u8>, _>::from_raw(width as u32, height as u32, raw)
            .ok_or("неверный размер кадра")?;
        Ok((image, [x, y]))
    }
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(Some(0)).collect()
}

fn window_for(title: &str) -> HWND {
    use windows_sys::Win32::UI::WindowsAndMessaging::FindWindowExW;
    let title = wide(title);
    let mut hwnd = std::ptr::null_mut();
    loop {
        hwnd =
            unsafe { FindWindowExW(std::ptr::null_mut(), hwnd, std::ptr::null(), title.as_ptr()) };
        if hwnd.is_null() {
            return hwnd;
        }
        let mut pid = 0;
        unsafe {
            GetWindowThreadProcessId(hwnd, &mut pid);
        }
        if pid == std::process::id() {
            return hwnd;
        }
    }
}

fn cloak_main(cloaked: bool) {
    use windows_sys::Win32::Graphics::Dwm::{DwmSetWindowAttribute, DWMWA_CLOAK};
    let value = i32::from(cloaked);
    let hwnd = window_for(WINDOW_TITLE);
    if !hwnd.is_null() {
        unsafe {
            DwmSetWindowAttribute(hwnd, DWMWA_CLOAK as u32, (&value as *const i32).cast(), 4);
        }
    }
}

fn place_overlay(origin: [i32; 2], size: Vec2) -> bool {
    unsafe {
        let hwnd = window_for(OVERLAY_TITLE);
        !hwnd.is_null()
            && SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                origin[0],
                origin[1],
                size.x as i32,
                size.y as i32,
                SWP_NOACTIVATE,
            ) != 0
    }
}

fn foreground_rect() -> Option<Rect> {
    use windows_sys::Win32::Graphics::Dwm::{
        DwmGetWindowAttribute, DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{GetShellWindow, GetWindowTextLengthW};
    unsafe {
        let mut hwnd = GetForegroundWindow();
        let own = window_for(WINDOW_TITLE);
        while !hwnd.is_null() {
            let mut pid = 0;
            GetWindowThreadProcessId(hwnd, &mut pid);
            if hwnd != own
                && hwnd != GetShellWindow()
                && pid != std::process::id()
                && IsWindowVisible(hwnd) != 0
                && IsIconic(hwnd) == 0
                && GetWindowTextLengthW(hwnd) > 0
            {
                let mut cloaked = 0u32;
                DwmGetWindowAttribute(
                    hwnd,
                    DWMWA_CLOAKED as u32,
                    (&mut cloaked as *mut u32).cast(),
                    4,
                );
                let mut rect = RECT::default();
                if cloaked == 0
                    && (DwmGetWindowAttribute(
                        hwnd,
                        DWMWA_EXTENDED_FRAME_BOUNDS as u32,
                        (&mut rect as *mut RECT).cast(),
                        std::mem::size_of::<RECT>() as u32,
                    ) >= 0
                        || GetWindowRect(hwnd, &mut rect) != 0)
                    && rect.right > rect.left
                    && rect.bottom > rect.top
                {
                    return Some(Rect::from_min_max(
                        Pos2::new(rect.left as f32, rect.top as f32),
                        Pos2::new(rect.right as f32, rect.bottom as f32),
                    ));
                }
            }
            hwnd = GetWindow(hwnd, GW_HWNDNEXT);
        }
        None
    }
}

fn monitor_info(point: POINT) -> Option<MONITORINFO> {
    unsafe {
        let monitor = MonitorFromPoint(point, 2);
        if monitor.is_null() {
            return None;
        }
        let mut info = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        (GetMonitorInfoW(monitor, &mut info) != 0).then_some(info)
    }
}

fn active_monitor_bounds() -> Option<RECT> {
    let mut point = POINT::default();
    if unsafe { GetCursorPos(&mut point) } == 0 {
        return None;
    }
    monitor_info(point).map(|info| info.rcMonitor)
}

fn monitor_work_area(monitor: RECT) -> Option<RECT> {
    monitor_info(POINT {
        x: (monitor.left + monitor.right) / 2,
        y: (monitor.top + monitor.bottom) / 2,
    })
    .map(|info| info.rcWork)
}

fn register_hotkeys(settings: &Settings) -> Result<(), String> {
    let mut conflicts = Vec::new();
    for (index, combo) in [&settings.hotkey_primary, &settings.hotkey_secondary]
        .into_iter()
        .enumerate()
    {
        if let Some((mods, vk)) = parse_hotkey(combo) {
            if unsafe { RegisterHotKey(std::ptr::null_mut(), index as i32 + 1, mods, vk) } == 0 {
                conflicts.push(combo.as_str());
            }
        }
    }
    if conflicts.is_empty() {
        Ok(())
    } else {
        Err(format!("Сочетания недоступны: {}", conflicts.join(", ")))
    }
}

fn unregister_hotkeys() {
    unsafe {
        for id in [1, 2] {
            UnregisterHotKey(std::ptr::null_mut(), id);
        }
    }
}

fn start_hotkeys(sender: Sender<WorkerMessage>, mut settings: Settings) -> Sender<HotkeyCommand> {
    let (commands, receive) = mpsc::channel();
    thread::spawn(move || {
        notify(
            &sender,
            WorkerMessage::HotkeyStatus(register_hotkeys(&settings)),
        );
        let mut paused = false;
        loop {
            match receive.recv_timeout(Duration::from_millis(12)) {
                Ok(HotkeyCommand::Listen(value)) if value != paused => {
                    paused = value;
                    if paused {
                        unregister_hotkeys();
                    } else {
                        notify(
                            &sender,
                            WorkerMessage::HotkeyStatus(register_hotkeys(&settings)),
                        );
                    }
                }
                Ok(HotkeyCommand::Apply(draft, path)) => {
                    let changed = draft.hotkey_primary != settings.hotkey_primary
                        || draft.hotkey_secondary != settings.hotkey_secondary;
                    let result = if changed || paused {
                        unregister_hotkeys();
                        paused = false;
                        register_hotkeys(&draft)
                            .and_then(|()| persist_settings(&path, &settings, &draft))
                    } else {
                        persist_settings(&path, &settings, &draft)
                    };
                    if result.is_ok() {
                        settings = draft.clone();
                    } else if changed {
                        unregister_hotkeys();
                        let _ = register_hotkeys(&settings);
                    }
                    notify(&sender, WorkerMessage::SettingsApplied(draft, result));
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
                _ => {}
            }
            unsafe {
                let mut message = MSG::default();
                while PeekMessageW(&mut message, std::ptr::null_mut(), 0, 0, PM_REMOVE) != 0 {
                    if message.message == WM_HOTKEY && !paused {
                        notify(&sender, WorkerMessage::Hotkey);
                    }
                }
            }
        }
        unregister_hotkeys();
    });
    commands
}

static TRAY_SENDER: OnceLock<Sender<WorkerMessage>> = OnceLock::new();
static APP_CONTEXT: OnceLock<egui::Context> = OnceLock::new();
fn notify(sender: &Sender<WorkerMessage>, message: WorkerMessage) {
    if sender.send(message).is_ok() {
        if let Some(ctx) = APP_CONTEXT.get() {
            ctx.request_repaint_of(egui::ViewportId::ROOT);
        }
        wake_hidden_main();
    }
}

fn wake_hidden_main() {
    use windows_sys::Win32::UI::WindowsAndMessaging::WM_PAINT;
    let hwnd = window_for(WINDOW_TITLE);
    if !hwnd.is_null() {
        unsafe {
            PostMessageW(hwnd, WM_PAINT, 0, 0);
        }
    }
}

const TRAY_CALLBACK: u32 = WM_APP + 21;
const TRAY_OPEN: u32 = WM_APP + 22;
const TRAY_CLASS: &str = "REimgTray";
unsafe extern "system" fn tray_wndproc(
    hwnd: HWND,
    msg: u32,
    wparam: usize,
    lparam: isize,
) -> isize {
    let event = match (msg, lparam as u32) {
        (TRAY_OPEN, _) | (TRAY_CALLBACK, WM_LBUTTONUP) => Some(WorkerMessage::ShowMain),
        (TRAY_CALLBACK, WM_RBUTTONUP) => {
            let menu = CreatePopupMenu();
            if menu.is_null() {
                return 0;
            }
            AppendMenuW(menu, MF_STRING, 1, wide("Открыть RE:img").as_ptr());
            AppendMenuW(menu, MF_STRING, 2, wide("Выделить область").as_ptr());
            AppendMenuW(menu, MF_STRING, 4, wide("Весь экран").as_ptr());
            AppendMenuW(menu, MF_STRING, 5, wide("Активное окно").as_ptr());
            AppendMenuW(menu, MF_STRING, 6, wide("Выделение Windows").as_ptr());
            AppendMenuW(menu, 0x800, 0, std::ptr::null());
            AppendMenuW(menu, MF_STRING, 3, wide("Выход").as_ptr());
            let target = foreground_rect();
            let mut point = POINT::default();
            GetCursorPos(&mut point);
            SetForegroundWindow(hwnd);
            let command = TrackPopupMenu(
                menu,
                TPM_RETURNCMD | TPM_LEFTALIGN | TPM_BOTTOMALIGN,
                point.x,
                point.y,
                0,
                hwnd,
                std::ptr::null(),
            );
            DestroyMenu(menu);
            PostMessageW(hwnd, WM_NULL, 0, 0);
            match command {
                1 => Some(WorkerMessage::ShowMain),
                2 => Some(WorkerMessage::TrayCapture(CaptureMode::Area, target)),
                4 => Some(WorkerMessage::TrayCapture(CaptureMode::Screen, target)),
                5 => Some(WorkerMessage::TrayCapture(CaptureMode::App, target)),
                6 => Some(WorkerMessage::TrayNative),
                3 => {
                    Shell_NotifyIconW(
                        NIM_DELETE,
                        &NOTIFYICONDATAW {
                            cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
                            hWnd: hwnd,
                            uID: 1,
                            ..Default::default()
                        },
                    );
                    // A hidden main viewport may not process its close event immediately.
                    thread::spawn(|| {
                        thread::sleep(Duration::from_millis(1200));
                        std::process::exit(0);
                    });
                    Some(WorkerMessage::Exit)
                }
                _ => None,
            }
        }
        _ => return DefWindowProcW(hwnd, msg, wparam, lparam),
    };
    if let (Some(tx), Some(event)) = (TRAY_SENDER.get(), event) {
        notify(tx, event);
    }
    0
}

fn start_tray(sender: Sender<WorkerMessage>) {
    let _ = TRAY_SENDER.set(sender.clone());
    thread::spawn(move || unsafe {
        let class_name = wide(TRAY_CLASS);
        let hinstance = GetModuleHandleW(std::ptr::null());
        let class = WNDCLASSW {
            lpfnWndProc: Some(tray_wndproc),
            hInstance: hinstance,
            lpszClassName: class_name.as_ptr(),
            ..Default::default()
        };
        RegisterClassW(&class);
        let hwnd = CreateWindowExW(
            0x00000080, // WS_EX_TOOLWINDOW
            class_name.as_ptr(),
            class_name.as_ptr(),
            0,
            0,
            0,
            0,
            0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            hinstance,
            std::ptr::null(),
        );
        if hwnd.is_null() {
            return;
        }
        let icon_path = app_data_dir().join("reimg.ico");
        let _ = fs::create_dir_all(app_data_dir());
        let _ = fs::write(&icon_path, include_bytes!("../assets/reimg.ico"));
        let icon_name = wide(&icon_path.to_string_lossy());
        let icon = LoadImageW(
            std::ptr::null_mut(),
            icon_name.as_ptr(),
            IMAGE_ICON,
            0,
            0,
            LR_LOADFROMFILE | LR_DEFAULTSIZE,
        );
        let mut data = NOTIFYICONDATAW::default();
        data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
        data.hWnd = hwnd;
        data.uID = 1;
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
        data.uCallbackMessage = TRAY_CALLBACK;
        data.hIcon = icon as _;
        let tip = wide("RE:img — скриншоты");
        data.szTip[..tip.len()].copy_from_slice(&tip);
        let ready = Shell_NotifyIconW(NIM_ADD, &data) != 0;
        notify(&sender, WorkerMessage::TrayReady(ready));
        let mut msg = MSG::default();
        while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        Shell_NotifyIconW(NIM_DELETE, &data);
    });
}

fn parse_hotkey(combo: &str) -> Option<(u32, u32)> {
    let (modifiers, key) = combo.rsplit_once('+')?;
    let mut flags = MOD_NOREPEAT;
    for modifier in modifiers.split('+').map(str::trim) {
        let flag = match modifier.to_ascii_lowercase().as_str() {
            "ctrl" | "control" => MOD_CONTROL,
            "alt" => MOD_ALT,
            "shift" => MOD_SHIFT,
            "win" | "windows" => MOD_WIN,
            _ => return None,
        };
        if flags & flag != 0 {
            return None;
        }
        flags |= flag;
    }
    let key = key.trim().to_ascii_uppercase();
    let vk = match key.as_str() {
        "SPACE" => 0x20,
        "ENTER" => 0x0D,
        "ESC" | "ESCAPE" => 0x1B,
        "TAB" => 0x09,
        "INSERT" => 0x2D,
        "DELETE" => 0x2E,
        "HOME" => 0x24,
        "END" => 0x23,
        "UP" | "ARROWUP" => 0x26,
        "DOWN" | "ARROWDOWN" => 0x28,
        "LEFT" | "ARROWLEFT" => 0x25,
        "RIGHT" | "ARROWRIGHT" => 0x27,
        "PAGEUP" => 0x21,
        "PAGEDOWN" => 0x22,
        "PRINTSCREEN" => 0x2C,
        key if key.len() == 1 && key.as_bytes()[0].is_ascii_alphanumeric() => {
            key.as_bytes()[0] as u32
        }
        key => {
            key.strip_prefix('F')?
                .parse::<u32>()
                .ok()
                .filter(|n| (1..=24).contains(n))?
                + 0x6F
        }
    };
    Some((flags, vk))
}

fn read_hotkey(ctx: &egui::Context) -> Option<String> {
    ctx.input(|i| {
        i.events.iter().find_map(|event| {
            let egui::Event::Key {
                key,
                physical_key,
                modifiers,
                pressed: true,
                repeat: false,
                ..
            } = event
            else {
                return None;
            };
            let mut keys = Vec::new();
            if modifiers.ctrl {
                keys.push("Ctrl");
            }
            if modifiers.alt {
                keys.push("Alt");
            }
            if modifiers.shift {
                keys.push("Shift");
            }
            if unsafe { GetAsyncKeyState(0x5B) < 0 || GetAsyncKeyState(0x5C) < 0 } {
                keys.push("Win");
            }
            if keys.is_empty() {
                return None;
            }
            let key = physical_key.unwrap_or(*key);
            keys.push(match key {
                egui::Key::ArrowUp => "Up",
                egui::Key::ArrowDown => "Down",
                egui::Key::ArrowLeft => "Left",
                egui::Key::ArrowRight => "Right",
                _ => key.name(),
            });
            let combo = keys.join(" + ");
            parse_hotkey(&combo).map(|_| combo)
        })
    })
}

fn validate_settings(settings: &Settings) -> Result<(), String> {
    let first =
        parse_hotkey(&settings.hotkey_primary).ok_or("Задайте основное сочетание клавиш.")?;
    let second = if settings.hotkey_secondary.is_empty() {
        None
    } else {
        Some(parse_hotkey(&settings.hotkey_secondary).ok_or("Запасное сочетание недоступно.")?)
    };
    if Some(first) == second {
        return Err("Основное и запасное сочетания должны различаться.".into());
    }
    let reserved = (MOD_WIN | MOD_SHIFT | MOD_NOREPEAT, b'S' as u32);
    if first == reserved || second == Some(reserved) {
        return Err("Win + Shift + S используется Windows.".into());
    }
    let folder = Path::new(&settings.folder);
    if !folder.is_absolute() || folder.is_file() {
        return Err("Укажите полный путь к папке скриншотов.".into());
    }
    Ok(())
}

fn persist_settings(path: &Path, previous: &Settings, draft: &Settings) -> Result<(), String> {
    let data = serde_json::to_vec_pretty(draft).map_err(|error| error.to_string())?;
    let temp = path.with_extension("tmp");
    let write = || -> std::io::Result<()> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&temp, data)?;
        fs::rename(&temp, path)
    };
    if previous.autostart != draft.autostart {
        set_autostart(draft.autostart)?;
    }
    if let Err(error) = write() {
        if previous.autostart != draft.autostart {
            let _ = set_autostart(previous.autostart);
        }
        let _ = fs::remove_file(temp);
        return Err(format!("Не удалось сохранить настройки: {error}"));
    }
    Ok(())
}

fn set_autostart(enabled: bool) -> Result<(), String> {
    use windows_sys::Win32::System::Registry::{
        RegDeleteValueW, RegSetKeyValueW, HKEY_CURRENT_USER, REG_SZ,
    };
    let key = wide(r"Software\Microsoft\Windows\CurrentVersion\Run");
    let name = wide("REimg");
    let executable = std::env::current_exe().map_err(|error| error.to_string())?;
    let command = wide(&format!("\"{}\"", executable.display()));
    let code = unsafe {
        if enabled {
            RegSetKeyValueW(
                HKEY_CURRENT_USER,
                key.as_ptr(),
                name.as_ptr(),
                REG_SZ,
                command.as_ptr().cast(),
                (command.len() * 2) as u32,
            )
        } else {
            use windows_sys::Win32::System::Registry::{RegCloseKey, RegOpenKeyExW, KEY_SET_VALUE};
            let mut handle = std::ptr::null_mut();
            let open = RegOpenKeyExW(
                HKEY_CURRENT_USER,
                key.as_ptr(),
                0,
                KEY_SET_VALUE,
                &mut handle,
            );
            if open == 0 {
                let code = RegDeleteValueW(handle, name.as_ptr());
                RegCloseKey(handle);
                code
            } else {
                open
            }
        }
    };
    if code == 0 || !enabled && code == 2 {
        Ok(())
    } else {
        Err(format!(
            "Не удалось изменить автозапуск (код Windows {code})."
        ))
    }
}

fn history_paths(dir: &Path) -> Vec<PathBuf> {
    let mut paths: Vec<_> = fs::read_dir(dir)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|entry| {
            let path = entry.path();
            if !path
                .extension()
                .is_some_and(|ext| ext.eq_ignore_ascii_case("png"))
            {
                return None;
            }
            let meta = entry.metadata().ok()?;
            meta.is_file()
                .then_some((meta.modified().unwrap_or(UNIX_EPOCH), path))
        })
        .collect();
    paths.sort_unstable_by(|a, b| b.cmp(a));
    paths.into_iter().map(|(_, path)| path).collect()
}

fn open_url_default(url: &str) -> Result<(), String> {
    use windows_sys::Win32::UI::Shell::ShellExecuteW;
    use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
    let result = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            wide("open").as_ptr(),
            wide(url).as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    if result as isize > 32 {
        Ok(())
    } else {
        Err("Windows не открыла ссылку".into())
    }
}

fn open_path(path: &Path) -> Result<(), String> {
    use windows_sys::Win32::UI::Shell::ShellExecuteW;
    use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
    let result = unsafe {
        ShellExecuteW(
            window_for(WINDOW_TITLE),
            wide("open").as_ptr(),
            wide(&path.to_string_lossy()).as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    if result as isize > 32 {
        Ok(())
    } else {
        Err(format!("Не удалось открыть: {}", path.display()))
    }
}

fn open_folder(folder: &str) -> Result<(), String> {
    let path = Path::new(folder);
    if !path.is_absolute() {
        return Err("Укажите полный путь к папке скриншотов.".into());
    }
    fs::create_dir_all(path).map_err(|error| format!("Не удалось открыть папку: {error}"))?;
    open_path(path)
}

static HISTORY_WRITE: Mutex<()> = Mutex::new(());

fn history_link(path: &Path) -> Option<url::Url> {
    let text = fs::read_to_string(path.with_extension("link")).ok()?;
    let link = url::Url::parse(text.trim()).ok()?;
    (matches!(link.scheme(), "https" | "http")
        && link.host_str().is_some()
        && link.username().is_empty()
        && link.password().is_none())
    .then_some(link)
}

fn save_history_link(image_path: &Path, link: &str) -> std::io::Result<()> {
    let _guard = HISTORY_WRITE.lock().unwrap();
    if !image_path.is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::NotFound,
            "снимка нет в истории",
        ));
    }
    let temp = image_path.with_extension("link.tmp");
    let result =
        fs::write(&temp, link).and_then(|()| fs::rename(&temp, image_path.with_extension("link")));
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

fn process_image(
    image: RgbaImage,
    action: CaptureAction,
    settings: &Settings,
    history: &Path,
    sender: &Sender<WorkerMessage>,
) -> Result<ImageOutcome, String> {
    if action != CaptureAction::Save {
        let mut last_error = None;
        for _ in 0..5 {
            match Clipboard::new().and_then(|mut clipboard| {
                clipboard.set_image(ImageData {
                    width: image.width() as usize,
                    height: image.height() as usize,
                    bytes: Cow::Borrowed(image.as_raw()),
                })
            }) {
                Ok(()) => {
                    last_error = None;
                    break;
                }
                Err(error) => {
                    last_error = Some(error);
                    thread::sleep(Duration::from_millis(35));
                }
            }
        }
        if let Some(error) = last_error {
            return Err(format!("Не удалось скопировать снимок: {error}"));
        }
    }
    let name = format!("REimg-{}-{}.png", std::process::id(), timestamp());
    let mut bytes = std::io::Cursor::new(Vec::new());
    image
        .write_to(&mut bytes, image::ImageFormat::Png)
        .map_err(|error| error.to_string())?;
    let bytes = bytes.into_inner();
    let mut status = "Снимок скопирован".to_owned();
    if action == CaptureAction::Save {
        let folder = Path::new(&settings.folder);
        let path = folder.join(&name);
        fs::create_dir_all(folder)
            .and_then(|()| fs::write(&path, &bytes))
            .map_err(|error| format!("Не удалось сохранить снимок: {error}"))?;
        status = format!("Сохранено: {}", path.display());
    }
    let history_path = history.join(&name);
    let history_result = (|| -> std::io::Result<()> {
        let _guard = HISTORY_WRITE.lock().unwrap();
        fs::create_dir_all(history)?;
        let temp = history_path.with_extension("tmp");
        fs::write(&temp, &bytes)?;
        fs::rename(temp, &history_path)?;
        for path in history_paths(history).into_iter().skip(20) {
            if fs::remove_file(&path).is_ok() {
                let _ = fs::remove_file(path.with_extension("link"));
            }
        }
        Ok(())
    })();
    if let Err(error) = history_result {
        status.push_str(&format!(". Ошибка записи в историю: {error}"));
    }
    if action == CaptureAction::Link {
        let path = std::env::temp_dir().join(name);
        fs::write(&path, bytes)
            .map_err(|error| format!("Не удалось подготовить файл для загрузки: {error}"))?;
        let result = upload::share(
            &path,
            ImageHost::from_label(&settings.image_host),
            settings.use_upload_fallback(),
            |percent, message| notify(sender, WorkerMessage::UploadProgress(percent, message)),
        );
        let _ = fs::remove_file(path);
        return result
            .map(|link| {
                let saved = save_history_link(&history_path, &link.url);
                ImageOutcome::Shared(link, saved.err().map(|error| error.to_string()))
            })
            .map_err(|error| format!("Загрузка не удалась. Снимок в буфере обмена. {error}"));
    }
    Ok(ImageOutcome::Local(status))
}

fn main() -> eframe::Result<()> {
    let instance = unsafe { CreateMutexW(std::ptr::null(), 0, wide("Local\\REimg").as_ptr()) };
    if !instance.is_null() && unsafe { GetLastError() } == ERROR_ALREADY_EXISTS {
        use windows_sys::Win32::UI::WindowsAndMessaging::FindWindowExW;
        unsafe {
            let tray = FindWindowExW(
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                wide(TRAY_CLASS).as_ptr(),
                std::ptr::null(),
            );
            let tray = if tray.is_null() {
                FindWindowExW(
                    windows_sys::Win32::UI::WindowsAndMessaging::HWND_MESSAGE,
                    std::ptr::null_mut(),
                    wide(TRAY_CLASS).as_ptr(),
                    std::ptr::null(),
                )
            } else {
                tray
            };
            if !tray.is_null() {
                PostMessageW(tray, TRAY_OPEN, 0, 0);
            }
        }
        return Ok(());
    }
    let icon = image::load_from_memory(include_bytes!("../assets/reimg-app.png"))
        .ok()
        .map(|image| {
            let rgba = image.thumbnail(128, 128).to_rgba8();
            egui::IconData {
                width: rgba.width(),
                height: rgba.height(),
                rgba: rgba.into_raw(),
            }
        });
    let mut viewport = egui::ViewportBuilder::default()
        .with_title(WINDOW_TITLE)
        .with_transparent(true)
        .with_decorations(false)
        .with_resizable(true)
        .with_inner_size([900.0, 760.0])
        .with_min_inner_size([720.0, 540.0]);
    if let Some(icon) = icon {
        viewport = viewport.with_icon(icon);
    }
    let options = eframe::NativeOptions {
        viewport,
        ..Default::default()
    };
    eframe::run_native(
        WINDOW_TITLE,
        options,
        Box::new(|cc| Ok(Box::new(ReimgApp::new(cc)))),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hotkeys_validate_keys_and_reserved_combinations() {
        assert_eq!(
            parse_hotkey("Ctrl + Up"),
            Some((MOD_CONTROL | MOD_NOREPEAT, 0x26))
        );
        assert!(parse_hotkey("Ctrl + Ctrl + S").is_none());
        assert!(parse_hotkey("Ctrl + Ю").is_none());
        let mut settings = Settings {
            folder: r"C:\Screenshots".into(),
            hotkey_primary: "Win + Shift + S".into(),
            ..Settings::default()
        };
        assert!(validate_settings(&settings).is_err());
        settings.hotkey_primary = "Ctrl + Up".into();
        settings.hotkey_secondary = "Control + ArrowUp".into();
        assert!(validate_settings(&settings).is_err());
        settings.hotkey_secondary.clear();
        assert!(validate_settings(&settings).is_ok());
    }

    #[test]
    fn monitor_coordinates_remain_relative_to_virtual_origin() {
        let monitor = RECT {
            left: 0,
            top: -200,
            right: 1920,
            bottom: 880,
        };
        let relative = local_monitor(monitor, [-1280, -200]);
        assert_eq!(relative.min, Pos2::new(1280.0, 0.0));
        assert_eq!(relative.size(), Vec2::new(1920.0, 1080.0));
    }
}
