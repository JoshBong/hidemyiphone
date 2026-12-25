import MapKit
import SwiftUI

struct MapScreen: View {
    @Environment(Phone.self) private var phone
    @State private var camera: MapCameraPosition = .userLocation(fallback: .automatic)
    @State private var picked: Spot?
    @State private var query = ""
    @State private var results: [Spot] = []
    @FocusState private var searching: Bool

    var body: some View {
        MapReader { map in
            Map(position: $camera) {
                UserAnnotation()
                if let picked { Marker(picked.name, coordinate: picked.coordinate) }
            }
            .mapControls { MapUserLocationButton(); MapCompass() }
            .onTapGesture { point in
                if searching {
                    searching = false
                } else if let place = map.convert(point, from: .local) {
                    picked = Spot(name: "Dropped pin", lat: place.latitude, lon: place.longitude)
                }
            }
        }
        .safeAreaInset(edge: .top) { search }
        .safeAreaInset(edge: .bottom) { panel }
        .task(id: query) { await find() }
    }

    // MARK: search

    private var search: some View {
        VStack(alignment: .leading, spacing: 0) {
            TextField("Search, or paste coordinates", text: $query)
                .focused($searching)
                .submitLabel(.search)
                .autocorrectionDisabled()
                .padding(14)
            if searching {
                ForEach(results) { spot in
                    Divider()
                    Button(spot.name) { show(spot) }
                        .lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(14)
                }
            }
        }
        .background(.regularMaterial, in: .rect(cornerRadius: 16))
        .padding(.horizontal)
    }

    private func show(_ spot: Spot) {
        picked = spot
        query = ""
        searching = false
        camera = .region(.init(center: spot.coordinate, latitudinalMeters: 1500, longitudinalMeters: 1500))
    }

    private func find() async {
        let text = query.trimmingCharacters(in: .whitespaces)
        guard !text.isEmpty else { results = []; return }
        let numbers = text.split(whereSeparator: { ", ".contains($0) }).compactMap { Double($0) }
        if numbers.count == 2, CLLocationCoordinate2DIsValid(.init(latitude: numbers[0], longitude: numbers[1])) {
            results = [Spot(name: text, lat: numbers[0], lon: numbers[1])]
            return
        }
        try? await Task.sleep(for: .milliseconds(300)) // wait for a pause in typing
        guard !Task.isCancelled else { return }
        let request = MKLocalSearch.Request()
        request.naturalLanguageQuery = text
        guard let found = try? await MKLocalSearch(request: request).start(), !Task.isCancelled else { return }
        results = found.mapItems.prefix(5).map {
            let place = $0.placemark
            let name = [$0.name, place.locality ?? place.country].compactMap { $0 }.joined(separator: ", ")
            return Spot(name: name, lat: place.coordinate.latitude, lon: place.coordinate.longitude)
        }
    }

    // MARK: bottom panel

    private var panel: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.headline)
                    Text(subtitle).font(.subheadline).foregroundStyle(.secondary)
                }
                Spacer()
                if phone.busy {
                    ProgressView()
                } else if phone.faking {
                    Button("Stop", role: .destructive) { Task { await phone.stop() } }
                        .buttonStyle(.borderedProminent)
                }
            }
            if let error = phone.error { Text(error).font(.footnote).foregroundStyle(.red) }
            if let picked {
                Divider()
                HStack {
                    Text(picked.name).lineLimit(1)
                    Spacer()
                    Button { phone.toggleSaved(picked) } label: {
                        Image(systemName: phone.isSaved(picked) ? "star.fill" : "star")
                    }
                    .accessibilityLabel(phone.isSaved(picked) ? "Remove from saved spots" : "Save this spot")
                }
                HStack {
                    Button { Task { await phone.go(to: picked) } } label: {
                        Text("Go here").frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    ForEach(Travel.allCases, id: \.self) { travel in
                        Button { Task { await phone.travel(to: picked, by: travel) } } label: {
                            Image(systemName: travel.icon)
                        }
                        .buttonStyle(.bordered)
                        .accessibilityLabel(travel == .walk ? "Walk there" : "Drive there")
                    }
                }
                .controlSize(.large)
                .disabled(phone.busy)
            }
            if !phone.saved.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack {
                        ForEach(phone.saved) { spot in
                            Button(spot.name) { show(spot) }.buttonStyle(.bordered).buttonBorderShape(.capsule)
                        }
                    }
                }
            }
        }
        .padding(18)
        .background(.regularMaterial, in: .rect(cornerRadius: 24))
        .padding(.horizontal)
    }

    private var title: String {
        guard let active = phone.active else { return phone.simulated ? "Fake location is on" : "Real location" }
        return active.travelling ? "To \(active.spot.name)" : active.spot.name
    }

    private var subtitle: String {
        guard let active = phone.active else {
            return phone.simulated ? "Set from somewhere else" : "Tap the map or search to move"
        }
        return active.confirmed ? "You can close the app. It stays until you stop it or restart." : "Not sure this went through"
    }
}
