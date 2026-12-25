//! hidemyiphone's on-phone core: the iPhone asks its own location service to hold a simulated spot or play a route.
//!
//! The app opens Apple's developer tunnel to the phone it runs on, sends one command, and closes it again. iOS then
//! keeps the simulation going by itself, so nothing has to stay running. It needs a pairing record made once by a
//! computer, Developer Mode with Apple's developer tools installed, and any Wi-Fi network at the moment of the command.

use std::{
    borrow::Cow,
    cell::Cell,
    ffi::{CStr, CString, c_char},
    future::Future,
    io,
    net::{Ipv4Addr, SocketAddr, SocketAddrV6},
    pin::Pin,
    time::Duration,
};

use idevice::{
    Idevice, IdeviceError, IdeviceService, ReadWrite, RsdService,
    core_device::CoreDeviceServiceClient,
    core_device_proxy::CoreDeviceProxy,
    heartbeat::HeartbeatClient,
    pairing_file::PairingFile,
    provider::IdeviceProvider,
    rsd::RsdHandshake,
};
use serde::{Deserialize, Serialize};

const LABEL: &str = "hidemyiphone";
const SERVICE: &str = "com.apple.coredevice.locationservice";
const FEATURE: &str = "com.apple.coredevice.feature.simulatelocation";
const ROUTE_STEP_M: f64 = 5.0;
const MAX_ROUTE_POINTS: usize = 1500;

// ---- what the app asks for, and what it gets back ----

#[derive(Deserialize)]
struct Request {
    /// path of the lockdown pairing record a computer made for this phone
    pairing: String,
    /// this phone's own address on Wi-Fi
    address: Ipv4Addr,
    #[serde(flatten)]
    command: Command,
}

#[derive(Deserialize, Debug, PartialEq)]
#[serde(tag = "do", rename_all = "lowercase")]
enum Command {
    Set { lat: f64, lon: f64 },
    Route { points: Vec<[f64; 2]>, speed: f64 },
    Clear,
    /// connect without changing anything, for setup and to read the boot id
    Check,
}

#[derive(Serialize, Debug, PartialEq)]
struct Reply {
    ok: bool,
    /// changes when the phone restarts, which ends a simulation
    #[serde(skip_serializing_if = "Option::is_none")]
    boot: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    code: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    message: Option<String>,
}

#[derive(Debug)]
struct Failure(&'static str, String);

impl Failure {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Failure(code, message.into())
    }
}

impl From<IdeviceError> for Failure {
    fn from(e: IdeviceError) -> Self {
        match e {
            IdeviceError::Socket(_) => Failure::new(
                "unreachable",
                "Couldn't reach this iPhone's developer service. Join a Wi-Fi network (any one works) and try again.",
            ),
            IdeviceError::InvalidHostID => {
                Failure::new("pairing", "This iPhone no longer trusts its pairing. Plug it into your computer once to renew it.")
            }
            e => {
                let text = e.to_string();
                if text.to_lowercase().contains("locked") || text.contains("PasswordProtected") {
                    Failure::new("locked", "Unlock your iPhone and try again.")
                } else {
                    Failure::new("device", text)
                }
            }
        }
    }
}

type Result<T> = std::result::Result<T, Failure>;

// ---- commands ----

impl Command {
    fn validate(&self) -> Result<()> {
        let on_map = |lat: f64, lon: f64| lat.abs() <= 90.0 && lon.abs() <= 180.0; // false for NaN too
        let ok = match self {
            Command::Set { lat, lon } => on_map(*lat, *lon),
            Command::Route { points, speed } => {
                points.len() >= 2 && speed.is_finite() && *speed > 0.0 && points.iter().all(|p| on_map(p[0], p[1]))
            }
            Command::Clear | Command::Check => true,
        };
        if ok { Ok(()) } else { Err(Failure::new("request", "That spot or route isn't valid.")) }
    }

    /// the CoreDevice action and its input, the same ones the desktop app sends
    fn action(&self) -> Option<(&'static str, plist::Dictionary)> {
        let real = plist::Value::Real;
        let dict = |entries: Vec<(&str, plist::Value)>| {
            entries.into_iter().map(|(k, v)| (k.to_string(), v)).collect::<plist::Dictionary>()
        };
        let point = |lat: f64, lon: f64| dict(vec![("latitude", real(lat)), ("longitude", real(lon))]);
        match self {
            Command::Set { lat, lon } => Some(("com.apple.coredevice.action.setsimulatedlocation", point(*lat, *lon))),
            Command::Clear => Some(("com.apple.coredevice.action.clearsimulatedlocation", plist::Dictionary::new())),
            Command::Route { points, speed } => {
                let waypoints =
                    thin(points).into_iter().map(|p| plist::Value::Dictionary(point(p[0], p[1]))).collect();
                let distance = dict(vec![("_0", real(ROUTE_STEP_M))]);
                Some((
                    "com.apple.coredevice.action.startlocationsimulation",
                    dict(vec![
                        ("waypoints", plist::Value::Array(waypoints)),
                        ("speed", real(*speed)),
                        ("pacing", plist::Value::Dictionary(dict(vec![("distance", plist::Value::Dictionary(distance))]))),
                    ]),
                ))
            }
            Command::Check => None,
        }
    }
}

fn metres(a: [f64; 2], b: [f64; 2]) -> f64 {
    let (la1, la2) = (a[0].to_radians(), b[0].to_radians());
    let dlon = (b[1] - a[1]).to_radians();
    let h = ((la2 - la1) / 2.0).sin().powi(2) + la1.cos() * la2.cos() * (dlon / 2.0).sin().powi(2);
    2.0 * 6_371_008.8 * h.sqrt().min(1.0).asin()
}

/// Drops points a few metres apart and caps the total; the phone only needs the turns.
fn thin(points: &[[f64; 2]]) -> Vec<[f64; 2]> {
    let last = points[points.len() - 1];
    let mut kept = vec![points[0]];
    for &p in &points[1..points.len() - 1] {
        if metres(kept[kept.len() - 1], p) >= 3.0 {
            kept.push(p);
        }
    }
    if kept.len() >= MAX_ROUTE_POINTS {
        let step = kept.len().div_ceil(MAX_ROUTE_POINTS - 1);
        kept = kept.into_iter().step_by(step).collect();
    }
    kept.push(last);
    kept
}

// ---- reaching this phone from itself ----

/// Connects to a port on this phone's own Wi-Fi address.
///
/// iOS refuses an app a plain connection there. An IPv6 socket that carries IPv4, bound to the loopback interface, gets
/// through, and the service sees an address on the phone's own network, which it requires. Found by zhosix/ldprobe.
async fn dial(address: Ipv4Addr, port: u16) -> io::Result<tokio::net::TcpStream> {
    use socket2::{Domain, Protocol, Socket, Type};
    let socket = Socket::new(Domain::IPV6, Type::STREAM, Some(Protocol::TCP))?;
    socket.set_only_v6(false)?;
    #[cfg(target_vendor = "apple")]
    {
        let loopback = unsafe { libc::if_nametoindex(c"lo0".as_ptr()) };
        socket.bind_device_by_index_v6(std::num::NonZeroU32::new(loopback))?;
    }
    socket.set_nonblocking(true)?;
    let to = SocketAddr::V6(SocketAddrV6::new(address.to_ipv6_mapped(), port, 0, 0));
    tokio::net::TcpSocket::from_std_stream(socket.into()).connect(to).await
}

#[derive(Debug)]
struct ThisPhone {
    address: Ipv4Addr,
    pairing: PairingFile,
}

impl IdeviceProvider for ThisPhone {
    fn connect(&self, port: u16) -> Pin<Box<dyn Future<Output = std::result::Result<Idevice, IdeviceError>> + Send>> {
        let address = self.address;
        Box::pin(async move {
            // It opens at once or not at all.
            let stream = tokio::time::timeout(Duration::from_secs(8), dial(address, port))
                .await
                .map_err(|_| IdeviceError::Socket(io::ErrorKind::TimedOut.into()))??;
            Ok(Idevice::new(Box::new(stream), LABEL))
        })
    }

    fn label(&self) -> &str {
        LABEL
    }

    fn get_pairing_file(
        &self,
    ) -> Pin<Box<dyn Future<Output = std::result::Result<PairingFile, IdeviceError>> + Send>> {
        let pairing = self.pairing.clone();
        Box::pin(async move { Ok(pairing) })
    }
}

struct LocationService(CoreDeviceServiceClient<Box<dyn ReadWrite>>);

impl RsdService for LocationService {
    fn rsd_service_name() -> Cow<'static, str> {
        Cow::Borrowed(SERVICE)
    }

    async fn from_stream(stream: Box<dyn ReadWrite>) -> std::result::Result<Self, IdeviceError> {
        Ok(Self(CoreDeviceServiceClient::new(stream).await?))
    }
}

/// iOS closes the tunnel unless someone keeps answering its heartbeat.
async fn answer_heartbeat(phone: &ThisPhone) -> Failure {
    let beat = async {
        let mut client = HeartbeatClient::connect(phone).await?;
        let mut interval = 15;
        loop {
            interval = client.get_marco(interval + 10).await?;
            client.send_polo().await?;
        }
    };
    let result: std::result::Result<(), IdeviceError> = beat.await;
    match result {
        Err(e) => e.into(),
        Ok(()) => unreachable!("the heartbeat loop only ends with an error"),
    }
}

/// One connection, one command. `sent` flips once the command is on its way, when a lost connection no longer means
/// that nothing happened.
async fn perform(phone: &ThisPhone, command: &Command, sent: &Cell<bool>) -> Result<Option<String>> {
    let proxy = CoreDeviceProxy::connect(phone).await?;
    let port = proxy.tunnel_info().server_rsd_port;
    let mut tunnel = proxy.create_software_tunnel()?.to_async_handle();
    let stream = tunnel.connect(port).await.map_err(IdeviceError::from)?;
    let mut handshake = RsdHandshake::new(stream).await?;
    if !handshake.services.contains_key(SERVICE) {
        // The computer installs these. They survive a restart, but not an iOS update.
        return Err(Failure::new("needs_tools", "Plug your iPhone into your computer and open hidemyiphone there once."));
    }
    let boot = handshake.properties.get("BootSessionUUID").and_then(plist::Value::as_string).map(str::to_string);
    if let Some((action, input)) = command.action() {
        let mut service = LocationService::connect_rsd(&mut tunnel, &mut handshake).await?;
        sent.set(true);
        service.0.invoke_with_plist_action(FEATURE, input, action).await?;
    }
    Ok(boot)
}

async fn run(request: &Request, limit: Duration) -> Result<Option<String>> {
    request.command.validate()?;
    let record = std::fs::read(&request.pairing)
        .map_err(|_| Failure::new("pairing", "Not set up yet. Plug your iPhone into your computer and open hidemyiphone there."))?;
    let pairing = PairingFile::from_bytes(&record)
        .map_err(|_| Failure::new("pairing", "The pairing file is damaged. Set it up again from your computer."))?;
    let phone = ThisPhone { address: request.address, pairing };
    let sent = Cell::new(false);
    let result = tokio::select! {
        result = perform(&phone, &request.command, &sent) => result,
        failure = answer_heartbeat(&phone) => Err(failure),
        _ = tokio::time::sleep(limit) => Err(Failure::new("timeout", "Your iPhone's developer service stopped answering. Try again.")),
    };
    result.map_err(|e| {
        if sent.get() { Failure::new("unsure", format!("The connection dropped before iOS confirmed it. {}", e.1)) } else { e }
    })
}

fn run_json(json: &str) -> Reply {
    let result = serde_json::from_str::<Request>(json)
        .map_err(|e| Failure::new("request", format!("Bad request: {e}")))
        .and_then(|request| {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .map_err(|e| Failure::new("device", e.to_string()))?;
            runtime.block_on(run(&request, Duration::from_secs(25)))
        });
    match result {
        Ok(boot) => Reply { ok: true, boot, code: None, message: None },
        Err(Failure(code, message)) => Reply { ok: false, boot: None, code: Some(code), message: Some(message) },
    }
}

// ---- C interface for Swift ----

/// Runs one request and returns its reply, both JSON. Blocks until done, so call it off the main thread. Free the
/// reply with `hmi_free`.
///
/// # Safety
/// `json` must be a valid, NUL-terminated string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn hmi_run(json: *const c_char) -> *mut c_char {
    let reply = std::panic::catch_unwind(|| {
        let json = unsafe { CStr::from_ptr(json) };
        run_json(&json.to_string_lossy())
    })
    .unwrap_or_else(|_| Reply {
        ok: false,
        boot: None,
        code: Some("crash"),
        message: Some("Something went wrong inside hidemyiphone.".into()),
    });
    let text = serde_json::to_string(&reply).unwrap_or_default();
    CString::new(text).unwrap_or_default().into_raw()
}

/// # Safety
/// `reply` must come from `hmi_run` and be freed only once.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn hmi_free(reply: *mut c_char) {
    if !reply.is_null() {
        drop(unsafe { CString::from_raw(reply) });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(command: &str) -> String {
        format!(r#"{{"pairing":"/nope","address":"127.0.0.1",{command}}}"#)
    }

    fn code(command: &str) -> &'static str {
        run_json(&request(command)).code.unwrap()
    }

    #[test]
    fn bad_requests_never_reach_the_phone() {
        assert_eq!(run_json("nonsense").code, Some("request"));
        assert_eq!(code(r#""do":"set","lat":91,"lon":0"#), "request");
        assert_eq!(code(r#""do":"route","points":[[1,1]],"speed":1"#), "request");
        assert_eq!(code(r#""do":"route","points":[[1,1],[2,2]],"speed":0"#), "request");
        assert_eq!(code(r#""do":"set","lat":1,"lon":1"#), "pairing"); // valid, but not set up
    }

    #[test]
    fn actions_match_the_desktop_app() {
        let (action, input) = Command::Set { lat: 48.85837, lon: 2.0 }.action().unwrap();
        assert_eq!(action, "com.apple.coredevice.action.setsimulatedlocation");
        assert_eq!(input.get("longitude"), Some(&plist::Value::Real(2.0))); // a real even when whole
        let (action, input) = Command::Route { points: vec![[40.0, -74.0], [40.001, -74.0]], speed: 5.0 }.action().unwrap();
        assert_eq!(action, "com.apple.coredevice.action.startlocationsimulation");
        assert_eq!(input.get("speed"), Some(&plist::Value::Real(5.0)));
        let pacing = input.get("pacing").unwrap().as_dictionary().unwrap();
        assert_eq!(pacing.get("distance").unwrap().as_dictionary().unwrap().get("_0"), Some(&plist::Value::Real(5.0)));
        assert_eq!(input.get("waypoints").unwrap().as_array().unwrap().len(), 2);
        assert!(Command::Check.action().is_none());
    }

    #[test]
    fn long_routes_are_thinned_but_keep_their_ends() {
        let points: Vec<[f64; 2]> = (0..9000).map(|i| [i as f64 / 10_000.0, 0.0]).collect();
        let kept = thin(&points);
        assert!(kept.len() <= MAX_ROUTE_POINTS);
        assert_eq!((kept[0], kept[kept.len() - 1]), (points[0], points[8999]));
        assert_eq!(thin(&[[1.0, 1.0], [1.0, 1.0]]).len(), 2);
    }

    #[tokio::test]
    async fn dials_an_ipv4_address_through_an_ipv6_socket() {
        let server = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = server.local_addr().unwrap().port();
        match dial(Ipv4Addr::LOCALHOST, port).await {
            Ok(_) => assert!(server.accept().await.unwrap().1.ip().is_loopback()),
            Err(e) if e.raw_os_error() == Some(libc::EAFNOSUPPORT) => eprintln!("skipped: no IPv6 on this machine"),
            Err(e) => panic!("{e}"),
        }
    }

    #[test]
    fn c_interface_round_trips() {
        let json = CString::new("{}").unwrap();
        let reply = unsafe { hmi_run(json.as_ptr()) };
        let text = unsafe { CStr::from_ptr(reply) }.to_str().unwrap().to_string();
        unsafe { hmi_free(reply) };
        assert!(text.contains(r#""ok":false"#) && text.contains(r#""code":"request""#), "{text}");
    }
}
