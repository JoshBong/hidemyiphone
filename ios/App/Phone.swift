import CoreLocation
import MapKit
import SwiftUI

struct Spot: Codable, Hashable, Identifiable {
    var name: String
    var lat: Double
    var lon: Double

    var id: String { "\(lat),\(lon)" }
    var coordinate: CLLocationCoordinate2D { .init(latitude: lat, longitude: lon) }
}

enum Travel: String, CaseIterable {
    case walk, drive

    var type: MKDirectionsTransportType { self == .walk ? .walking : .automobile }
    var icon: String { self == .walk ? "figure.walk" : "car.fill" }
}

@MainActor @Observable
final class Phone {
    /// What this app last asked the iPhone to do. iOS keeps doing it after the app closes, until Stop or a restart.
    struct Active: Codable {
        var spot: Spot
        var travelling = false
        var boot: String?
        /// false while a command's answer is missing: the iPhone may or may not be doing it
        var confirmed = false
    }

    private(set) var active: Active? = Phone.load("active") { didSet { store("active", active) } }
    private(set) var saved: [Spot] = Phone.load("saved") ?? [] { didSet { store("saved", saved) } }
    private(set) var paired = false
    private(set) var busy = false
    private(set) var here: CLLocation?
    var error: String?

    /// iOS marks simulated positions, so this also notices one set from a computer.
    var simulated: Bool { here?.sourceInformation?.isSimulatedBySoftware == true }
    var faking: Bool { active != nil || simulated }

    /// Runs while the app is on screen.
    func watch() async {
        Pairing.collect()
        paired = Pairing.exists
        await noticeRestart()
        let manager = CLLocationManager()
        if manager.authorizationStatus == .notDetermined { manager.requestWhenInUseAuthorization() }
        do {
            for try await update in CLLocationUpdate.liveUpdates() {
                if let location = update.location { here = location }
            }
        } catch {
            here = nil // no permission; the app still works, it just can't show the dot
        }
    }

    func importPairing(_ url: URL) {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        do {
            try Pairing.save(Data(contentsOf: url))
            paired = true
        } catch {
            self.error = error.localizedDescription
        }
    }

    // MARK: commands

    func go(to spot: Spot) async {
        await perform(Request(do: "set", lat: spot.lat, lon: spot.lon), then: Active(spot: spot))
    }

    func travel(to spot: Spot, by travel: Travel) async {
        guard let start = here?.coordinate ?? active?.spot.coordinate else {
            error = "Go somewhere first, then travel from there."
            return
        }
        let request = MKDirections.Request()
        request.source = MKMapItem(placemark: MKPlacemark(coordinate: start))
        request.destination = MKMapItem(placemark: MKPlacemark(coordinate: spot.coordinate))
        request.transportType = travel.type
        do {
            guard let route = try await MKDirections(request: request).calculate().routes.first else { return }
            let line = route.polyline
            var points = [CLLocationCoordinate2D](repeating: .init(), count: line.pointCount)
            line.getCoordinates(&points, range: NSRange(location: 0, length: line.pointCount))
            let speed = max(1, route.distance / max(1, route.expectedTravelTime))
            await perform(
                Request(do: "route", points: points.map { [$0.latitude, $0.longitude] }, speed: speed),
                then: Active(spot: spot, travelling: true)
            )
        } catch {
            self.error = "No route from here to there."
        }
    }

    func stop() async {
        await perform(Request(do: "clear"), then: nil)
    }

    private func perform(_ request: Request, then next: Active?) async {
        guard !busy else { return }
        busy = true
        // The command takes a second or so; let it finish if the app is closed right after the tap.
        let background = UIApplication.shared.beginBackgroundTask()
        defer {
            busy = false
            UIApplication.shared.endBackgroundTask(background)
        }
        let before = active
        // Saved as unconfirmed first, so being killed halfway never ends in a wrong "real location".
        if let next { active = next } else { active?.confirmed = false }
        do {
            let boot = try await Core.run(request)
            active = next
            active?.boot = boot
            active?.confirmed = true
            error = nil
        } catch {
            if (error as? Failure)?.code != "unsure" { active = before }
            self.error = error.localizedDescription
        }
    }

    /// A restart ends every simulation, and nobody tells the app.
    private func noticeRestart() async {
        guard let boot = active?.boot, !busy else { return }
        busy = true
        defer { busy = false }
        if let now = try? await Core.run(Request(do: "check")), now != boot { active = nil }
    }

    // MARK: saved spots

    func isSaved(_ spot: Spot) -> Bool { saved.contains { $0.id == spot.id } }

    func toggleSaved(_ spot: Spot) {
        if isSaved(spot) { saved.removeAll { $0.id == spot.id } } else { saved.insert(spot, at: 0) }
    }

    private func store(_ key: String, _ value: some Encodable) {
        UserDefaults.standard.set(try? JSONEncoder().encode(value), forKey: key)
    }

    private static func load<T: Decodable>(_ key: String) -> T? {
        UserDefaults.standard.data(forKey: key).flatMap { try? JSONDecoder().decode(T.self, from: $0) }
    }
}
