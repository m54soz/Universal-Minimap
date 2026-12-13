#define NOMINMAX
#include <winsock2.h>
#include <windows.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <mutex>
#include <new>
#include <thread>

namespace {
constexpr std::size_t motion_size = 88;
constexpr double heading_window = .014;
constexpr double max_heading_window = .060;

struct ReceivedMotion {
    double timestamp;
    std::array<unsigned char, motion_size> packet;
};

struct RecentMotion {
    ReceivedMotion previous, latest, heading_anchor;
};

#ifdef UMM_TELEMETRY_TRACE
struct ReceiptTrace { double timestamp, tag; };
#endif

bool valid_packet(const unsigned char* packet, int bytes) {
    if (bytes != motion_size || std::memcmp(packet, "BNG1", 4) != 0) return false;
    float fields[21];
    std::memcpy(fields, packet + 4, sizeof(fields));
    for (int index = 0; index < 6; ++index) {
        if (!std::isfinite(fields[index]) || (index < 3 && std::abs(fields[index]) > 1.e8)) return false;
    }
    return std::isfinite(fields[14]);
}

class MotionReader {
public:
    explicit MotionReader(SOCKET source) : socket(source) {}

    ~MotionReader() {
        if (worker.joinable()) {
            WSASetEvent(stop);
            worker.join();
        }
        if (attached) WSAEventSelect(socket, nullptr, 0);
        if (stop != WSA_INVALID_EVENT) WSACloseEvent(stop);
        if (pending != WSA_INVALID_EVENT) WSACloseEvent(pending);
    }

    bool start() {
        LARGE_INTEGER ticks{};
        if (!QueryPerformanceFrequency(&ticks) || ticks.QuadPart <= 0) return false;
        frequency = static_cast<double>(ticks.QuadPart);
        stop = WSACreateEvent();
        pending = WSACreateEvent();
        if (stop == WSA_INVALID_EVENT || pending == WSA_INVALID_EVENT) return false;
        if (WSAEventSelect(socket, pending, FD_READ) != 0) return false;
        attached = true;
        try {
            worker = std::thread([this] { receive(); });
        } catch (const std::system_error&) {
            return false;
        }
        return true;
    }

    bool take(ReceivedMotion& out) {
        std::lock_guard<std::mutex> guard(samples);
        if (!available) return false;
        out = latest;
        available = false;
        return true;
    }

    bool recent(double after, RecentMotion& out) {
        std::lock_guard<std::mutex> guard(samples);
        if (latest.timestamp <= after || motion_count < 2) return false;
        out = {past(1), latest, {}};
        if (latest.timestamp - out.previous.timestamp < heading_window) {
            for (std::size_t offset = 2; offset < std::min(motion_count, history.size()); ++offset) {
                const auto& candidate = past(offset);
                const double age = latest.timestamp - candidate.timestamp;
                if (age >= heading_window) {
                    if (age <= max_heading_window) out.heading_anchor = candidate;
                    break;
                }
            }
        }
        return true;
    }

#ifdef UMM_TELEMETRY_TRACE
    unsigned trace(ReceiptTrace* out, unsigned capacity) {
        std::lock_guard<std::mutex> guard(samples);
        const auto count = std::min({total, static_cast<unsigned>(receipts.size()), capacity});
        for (unsigned i = 0; i < count; ++i) out[i] = receipts[(total - count + i) % receipts.size()];
        return count;
    }
#endif

private:
    SOCKET socket;
    WSAEVENT stop = WSA_INVALID_EVENT, pending = WSA_INVALID_EVENT;
    bool attached = false, available = false;
    double frequency = 0.;
    std::thread worker;
    std::mutex samples;
    ReceivedMotion latest{};
    std::array<ReceivedMotion, 16> history{};
    std::size_t motion_count = 0;
#ifdef UMM_TELEMETRY_TRACE
    std::array<ReceiptTrace, 512> receipts{};
    unsigned total = 0;
#endif

    const ReceivedMotion& past(std::size_t offset) const {
        return history[(motion_count - offset - 1) % history.size()];
    }

    void receive() {
        const WSAEVENT handles[] = {stop, pending};
        for (;;) {
            if (WaitForMultipleObjects(2, handles, FALSE, INFINITE) != WAIT_OBJECT_0 + 1) return;
            WSANETWORKEVENTS event{};
            if (WSAEnumNetworkEvents(socket, pending, &event) != 0) return;
            // Bound each drain so a busy sender cannot delay closing the receiver.
            for (unsigned i = 0; i < 32; ++i) {
                unsigned char data[1024];
                const auto bytes = recv(socket, reinterpret_cast<char*>(data), sizeof(data), 0);
                if (bytes == SOCKET_ERROR) {
                    const auto code = WSAGetLastError();
                    if (code == WSAEWOULDBLOCK) break;
                    if (code == WSAEMSGSIZE || code == WSAECONNRESET) continue;
                    return;
                }
                LARGE_INTEGER stamp{};
                QueryPerformanceCounter(&stamp);
                if (!valid_packet(data, bytes)) continue;
                std::lock_guard<std::mutex> guard(samples);
                latest.timestamp = static_cast<double>(stamp.QuadPart) / frequency;
                std::memcpy(latest.packet.data(), data, motion_size);
                history[motion_count++ % history.size()] = latest;
                available = true;
#ifdef UMM_TELEMETRY_TRACE
                float tag;
                std::memcpy(&tag, data + motion_size - sizeof(tag), sizeof(tag));
                receipts[total++ % receipts.size()] = {latest.timestamp, std::isfinite(tag) ? tag : 0.};
#endif
            }
        }
    }
};
}

extern "C" __declspec(dllexport) MotionReader* minimap_motion_start(SOCKET source) {
    auto reader = std::unique_ptr<MotionReader>(new (std::nothrow) MotionReader(source));
    return reader && reader->start() ? reader.release() : nullptr;
}

extern "C" __declspec(dllexport) int minimap_motion_take(MotionReader* reader, ReceivedMotion* sample) {
    return reader && sample && reader->take(*sample);
}

extern "C" __declspec(dllexport) int minimap_motion_recent(MotionReader* reader, double after, ReceivedMotion* pair) {
    RecentMotion motion{};
    if (!reader || !pair || !reader->recent(after, motion)) return 0;
    pair[0] = motion.previous;
    pair[1] = motion.latest;
    return 1;
}

extern "C" __declspec(dllexport) int minimap_motion_recent_with_history(MotionReader* reader, double after, RecentMotion* motion) {
    return reader && motion && reader->recent(after, *motion);
}

extern "C" __declspec(dllexport) void minimap_motion_stop(MotionReader* reader) { delete reader; }

#ifdef UMM_TELEMETRY_TRACE
extern "C" __declspec(dllexport) unsigned minimap_motion_trace(MotionReader* reader, ReceiptTrace* out, unsigned count) {
    return reader && out ? reader->trace(out, count) : 0;
}
#endif
