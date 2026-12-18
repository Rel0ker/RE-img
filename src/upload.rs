use std::{
    io::{BufReader, Read},
    os::windows::process::CommandExt,
    path::Path,
    process::{Command, Stdio},
    thread,
};

use serde_json::Value;
use url::Url;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum ImageHost {
    GoRe,
    ImgLink,
    Catbox,
    Litterbox,
}

impl ImageHost {
    pub(crate) const ALL: [Self; 4] = [Self::GoRe, Self::ImgLink, Self::Catbox, Self::Litterbox];

    pub(crate) fn label(self) -> &'static str {
        match self {
            Self::GoRe => "go-re.ru",
            Self::ImgLink => "ImgLink",
            Self::Catbox => "Catbox",
            Self::Litterbox => "Litterbox",
        }
    }

    pub(crate) fn from_label(label: &str) -> Self {
        Self::ALL
            .into_iter()
            .find(|host| host.label().eq_ignore_ascii_case(label))
            .unwrap_or(Self::GoRe)
    }

    fn upload(
        self,
        path: &Path,
        progress: &mut impl FnMut(u8, String),
    ) -> Result<String, RequestError> {
        let (endpoint, field, params): (&str, &str, &[&str]) = match self {
            Self::GoRe => ("https://go-re.ru/api.php?mode=media", "files[]", &[]),
            Self::ImgLink => (
                "https://imglink.cc/api/upload",
                "file",
                &["visibility=private"],
            ),
            Self::Catbox => (
                "https://catbox.moe/user/api.php",
                "fileToUpload",
                &["reqtype=fileupload"],
            ),
            Self::Litterbox => (
                "https://litterbox.catbox.moe/resources/internals/api.php",
                "fileToUpload",
                &["reqtype=fileupload", "time=72h"],
            ),
        };
        let mut command = curl(6, 40);
        command.arg(endpoint);
        for param in params {
            command.args(["--form-string", param]);
        }
        let file = path
            .file_name()
            .and_then(|name| name.to_str())
            .ok_or_else(|| RequestError::new("Недопустимое имя файла"))?;
        let directory = path
            .parent()
            .ok_or_else(|| RequestError::new("Недопустимый путь к файлу"))?;
        command
            .current_dir(directory)
            .args(["--form", &format!("{field}=@{file};type=image/png")]);

        progress(5, format!("Подключение · {}", self.label()));
        let body = request_with_progress(command, |percent| {
            progress(
                5 + (u16::from(percent) * 80 / 100) as u8,
                format!("Загрузка · {}", self.label()),
            );
        })?;
        progress(85, format!("Ответ получен · {}", self.label()));
        let url = match self {
            Self::ImgLink => serde_json::from_str::<Value>(&body)
                .ok()
                .and_then(|value| {
                    http_url(
                        value
                            .get("images")?
                            .as_array()?
                            .first()?
                            .get("url")?
                            .as_str()?,
                        None,
                    )
                })
                .filter(|url| url.host_str() == Some("imglink.cc")),
            Self::Catbox => {
                http_url(&body, None).filter(|url| url.host_str() == Some("files.catbox.moe"))
            }
            Self::Litterbox => {
                http_url(&body, None).filter(|url| url.host_str() == Some("litter.catbox.moe"))
            }
            Self::GoRe => response_url(&body, Some("https://go-re.ru/"), None),
        };
        url.map(|url| url.to_string()).ok_or_else(|| {
            RequestError::new(
                server_detail(&body).unwrap_or_else(|| "Сервис не вернул прямую ссылку".into()),
            )
        })
    }
}

pub(crate) struct UploadedLink {
    pub(crate) host: ImageHost,
    pub(crate) url: String,
}

pub(crate) fn share(
    path: &Path,
    preferred: ImageHost,
    use_fallback: bool,
    mut progress: impl FnMut(u8, String),
) -> Result<UploadedLink, String> {
    let progress = std::cell::RefCell::new(&mut progress);
    share_with(
        preferred,
        use_fallback,
        |host| host.upload(path, &mut **progress.borrow_mut()),
        |url, unreachable| {
            (progress.borrow_mut())(90, "Создаём короткую ссылку".into());
            shorten(url, unreachable)
        },
    )
}

fn share_with(
    preferred: ImageHost,
    use_fallback: bool,
    mut upload: impl FnMut(ImageHost) -> Result<String, RequestError>,
    mut shorten: impl FnMut(&str, bool) -> Option<String>,
) -> Result<UploadedLink, String> {
    let order = std::iter::once(preferred).chain(
        [
            ImageHost::ImgLink,
            ImageHost::GoRe,
            ImageHost::Catbox,
            ImageHost::Litterbox,
        ]
        .into_iter()
        .filter(|&host| use_fallback && host != preferred),
    );
    let mut go_re_unreachable = false;
    let mut errors = Vec::new();
    for host in order {
        match upload(host) {
            Ok(direct) => {
                let url = shorten(&direct, go_re_unreachable).unwrap_or(direct);
                return Ok(UploadedLink { host, url });
            }
            Err(error) => {
                if host == ImageHost::GoRe && error.unreachable {
                    go_re_unreachable = true;
                }
                errors.push(format!("{}: {}", host.label(), error.detail));
            }
        }
    }
    Err(errors.join(" · "))
}

fn shorten(direct: &str, go_re_unreachable: bool) -> Option<String> {
    let run = |endpoint, host, get, format| {
        let mut command = curl(4, 9);
        command.args(["--data-urlencode", &format!("url={direct}")]);
        if get {
            command.arg("--get");
        }
        if let Some(format) = format {
            command.args(["--data", format]);
        }
        command.arg(endpoint);
        let body = request(command).ok()?;
        let url = response_url(&body, None, Some(direct))?;
        (url.host_str() == Some(host)).then(|| url.to_string())
    };
    (!go_re_unreachable)
        .then(|| {
            run(
                "https://go-re.ru/api.php?mode=short",
                "go-re.ru",
                false,
                Some("format=text"),
            )
        })
        .flatten()
        .or_else(|| {
            run(
                "https://is.gd/create.php",
                "is.gd",
                true,
                Some("format=simple"),
            )
        })
        .or_else(|| run("https://clck.ru/--", "clck.ru", true, None))
}

struct RequestError {
    detail: String,
    unreachable: bool,
}

impl RequestError {
    fn new(detail: impl Into<String>) -> Self {
        Self {
            detail: detail.into(),
            unreachable: false,
        }
    }
}

fn curl(connect_timeout: u32, max_time: u32) -> Command {
    let mut command = Command::new("curl.exe");
    command
        .args([
            "--disable",
            "--silent",
            "--show-error",
            "--connect-timeout",
            &connect_timeout.to_string(),
            "--max-time",
            &max_time.to_string(),
            "--write-out",
            "\n%{http_code} %{time_appconnect}",
            "--user-agent",
            concat!("REimg/", env!("CARGO_PKG_VERSION")),
        ])
        .creation_flags(0x08000000);
    command
}

fn request(mut command: Command) -> Result<String, RequestError> {
    let result = command
        .output()
        .map_err(|error| RequestError::new(format!("Не удалось запустить curl.exe: {error}")))?;
    parse_result(result)
}

fn request_with_progress(
    mut command: Command,
    mut progress: impl FnMut(u8),
) -> Result<String, RequestError> {
    // curl's standard progress meter includes the percentage of the request body sent.
    command
        .args(["--no-silent"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = command
        .spawn()
        .map_err(|error| RequestError::new(format!("Не удалось запустить curl.exe: {error}")))?;
    let stdout = child.stdout.take().unwrap();
    let reader = thread::spawn(move || {
        let mut bytes = Vec::new();
        let _ = BufReader::new(stdout).read_to_end(&mut bytes);
        bytes
    });
    let mut stderr = Vec::new();
    let mut line = Vec::new();
    let mut last = None;
    for byte in BufReader::new(child.stderr.take().unwrap())
        .bytes()
        .map_while(Result::ok)
    {
        if matches!(byte, b'\r' | b'\n') {
            let value = String::from_utf8_lossy(&line);
            let fields: Vec<_> = value.split_whitespace().collect();
            // Newer curl versions omit time columns for fast transfers.
            if fields.len() >= 8 && fields[0].parse::<u8>().is_ok() {
                if let Ok(percent) = fields[4].parse::<u8>() {
                    if last != Some(percent) {
                        last = Some(percent);
                        progress(percent.min(100));
                    }
                }
            } else if value.starts_with("curl:") {
                stderr.extend_from_slice(&line);
                stderr.push(b'\n');
            }
            line.clear();
        } else {
            line.push(byte);
        }
    }
    stderr.extend_from_slice(&line);
    let status = child
        .wait()
        .map_err(|error| RequestError::new(error.to_string()))?;
    let stdout = reader.join().unwrap_or_default();
    parse_result(std::process::Output {
        status,
        stdout,
        stderr,
    })
}

fn parse_result(result: std::process::Output) -> Result<String, RequestError> {
    let output = String::from_utf8_lossy(&result.stdout);
    let (body, metrics) = output.rsplit_once('\n').unwrap_or((&output, ""));
    let (status, tls_ready) = metrics.trim().split_once(' ').unwrap_or(("", ""));
    let status = status.parse::<u16>().unwrap_or_default();
    if !result.status.success() {
        let code = result.status.code().unwrap_or_default();
        let unreachable = matches!(code, 5..=7)
            || (code == 28 && status == 0 && tls_ready.parse::<f64>() == Ok(0.0));
        let detail = match code {
            5 | 6 => "Не удалось найти адрес сервиса".to_owned(),
            7 => "Не удалось подключиться".to_owned(),
            28 if unreachable => "Сервис не ответил при подключении".to_owned(),
            28 => "Сервис не успел завершить запрос".to_owned(),
            _ => String::from_utf8_lossy(&result.stderr)
                .trim()
                .chars()
                .take(180)
                .collect(),
        };
        return Err(RequestError {
            detail,
            unreachable,
        });
    }
    if !(200..300).contains(&status) {
        let detail = server_detail(body).map_or_else(
            || format!("HTTP {status}"),
            |body| format!("HTTP {status}: {body}"),
        );
        return Err(RequestError::new(detail));
    }
    Ok(body.trim().to_owned())
}

fn server_detail(body: &str) -> Option<String> {
    let json = serde_json::from_str::<Value>(body).ok();
    let message = match &json {
        Some(value) => ["message", "error"]
            .into_iter()
            .filter_map(|key| value.get(key))
            .find_map(Value::as_str)?,
        None => body.trim(),
    };
    if message.is_empty() || message.contains(['<', '>']) || message.starts_with("https://") {
        return None;
    }
    Some(
        message
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .chars()
            .take(160)
            .collect(),
    )
}

fn http_url(text: &str, base: Option<&str>) -> Option<Url> {
    let text = text.trim();
    if text.is_empty()
        || text
            .chars()
            .any(|c| c.is_whitespace() || matches!(c, '<' | '>' | '"' | '\''))
    {
        return None;
    }
    let url = Url::parse(text).ok().or_else(|| {
        if !["/", "media/", "uploads/", "files/"]
            .iter()
            .any(|prefix| text.starts_with(prefix))
        {
            return None;
        }
        Url::parse(base?).ok()?.join(text).ok()
    })?;
    (matches!(url.scheme(), "http" | "https")
        && url.host_str().is_some()
        && url.username().is_empty()
        && url.password().is_none())
    .then_some(url)
}

fn response_url(raw: &str, base: Option<&str>, original: Option<&str>) -> Option<Url> {
    fn find(value: &Value, normalize: &impl Fn(&str) -> Option<Url>) -> Option<Url> {
        match value {
            Value::Object(map) => {
                if map.get("success").and_then(Value::as_bool) == Some(false) {
                    return None;
                }
                [
                    "short_url",
                    "shortUrl",
                    "short_link",
                    "shortLink",
                    "download_url",
                    "file_url",
                    "url",
                    "link",
                ]
                .into_iter()
                .filter_map(|key| map.get(key))
                .find_map(|value| find(value, normalize))
                .or_else(|| {
                    map.iter()
                        .filter(|(key, _)| {
                            !matches!(
                                key.as_str(),
                                "error" | "message" | "thumbnail" | "delete" | "editToken"
                            )
                        })
                        .find_map(|(_, value)| find(value, normalize))
                })
            }
            Value::Array(values) => values.iter().find_map(|value| find(value, normalize)),
            Value::String(text) => normalize(text),
            _ => None,
        }
    }
    let normalize = |text: &str| {
        let url = http_url(text, base)?;
        let same = original.is_some_and(|original| {
            original.trim_end_matches('/') == url.as_str().trim_end_matches('/')
        });
        (!same).then_some(url)
    };
    match serde_json::from_str::<Value>(raw) {
        Ok(value) => find(&value, &normalize),
        Err(_) => raw.lines().find_map(normalize),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_use_imglink_after_timeout_and_skip_second_connection_to_go_re() {
        let mut attempted = Vec::new();
        let direct = "https://imglink.cc/cdn/probe.png";
        let result = share_with(
            ImageHost::GoRe,
            true,
            |host| {
                attempted.push(host);
                match host {
                    ImageHost::GoRe => Err(RequestError {
                        detail: "timeout".into(),
                        unreachable: true,
                    }),
                    ImageHost::ImgLink => Ok(direct.into()),
                    _ => panic!("unexpected extra upload"),
                }
            },
            |url, go_re_unreachable| {
                assert_eq!(url, direct);
                assert!(go_re_unreachable);
                None
            },
        )
        .unwrap();
        assert_eq!(attempted, [ImageHost::GoRe, ImageHost::ImgLink]);
        assert_eq!(result.host, ImageHost::ImgLink);
        assert_eq!(result.url, direct);
    }

    #[test]
    fn keeps_using_go_re_for_shortening_after_an_http_upload_error() {
        let result = share_with(
            ImageHost::GoRe,
            true,
            |host| match host {
                ImageHost::GoRe => Err(RequestError::new("HTTP 503")),
                ImageHost::ImgLink => Ok("https://imglink.cc/cdn/probe.png".into()),
                _ => panic!("unexpected extra upload"),
            },
            |_, go_re_unreachable| {
                assert!(!go_re_unreachable);
                Some("https://go-re.ru/abc".into())
            },
        )
        .unwrap();
        assert_eq!(result.url, "https://go-re.ru/abc");
    }

    #[test]
    fn selected_host_is_respected_when_fallback_is_off() {
        let result = share_with(
            ImageHost::Catbox,
            false,
            |host| {
                assert_eq!(host, ImageHost::Catbox);
                Err(RequestError::new("HTTP 412: Invalid uploader"))
            },
            |_, _| panic!("should not shorten when upload failed"),
        );
        assert_eq!(
            result.err().as_deref(),
            Some("Catbox: HTTP 412: Invalid uploader")
        );
    }

    #[test]
    fn link_extraction_prefers_short_links_and_keeps_response_details() {
        let original = "https://example.com/image.png";
        assert_eq!(response_url(r#"{"url":"https://example.com/image.png","data":{"shortUrl":"https://go-re.ru/abc"}}"#, None, Some(original)).as_ref().map(Url::as_str), Some("https://go-re.ru/abc"));
        assert_eq!(
            response_url(
                r#"{"files":[{"url":"/media/a.png"}]}"#,
                Some("https://go-re.ru/"),
                None
            )
            .as_ref()
            .map(Url::as_str),
            Some("https://go-re.ru/media/a.png")
        );
        assert!(response_url(
            r#"{"success":false,"url":"https://go-re.ru/abc"}"#,
            None,
            None
        )
        .is_none());
        assert!(response_url("https://go-re.ru/abc with text", None, None).is_none());
        assert_eq!(
            server_detail("Invalid uploader").as_deref(),
            Some("Invalid uploader")
        );
        assert_eq!(server_detail("<html>error</html>"), None);
    }
}
