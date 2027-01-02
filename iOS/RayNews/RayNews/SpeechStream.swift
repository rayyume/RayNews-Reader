import AudioToolbox
import Foundation

/// Decodes only enough of an in-flight MP3 for playback. The completed file
/// stays in memory and is handed to AVAudioPlayer for seeking.
nonisolated final class SpeechStream {
    enum StreamError: Error { case invalidAudio, outputUnavailable, tooLarge }
    static let limit = 64 * 1024 * 1024 // Same per-job limit as the server.

    private var parser: AudioFileStreamID?
    private var queue: AudioQueueRef?
    private var format = AudioStreamBasicDescription()
    private var failure: StreamError?
    private var consumed = 0
    private var secondsQueued: Double = 0
    private(set) var data = Data()
    private let pool = BufferPool()

    // The output callback runs on an audio thread. It only recycles buffers.
    // AudioQueueDispose releases every allocation after callbacks have stopped.
    private final class BufferPool {
        private let lock = NSLock()
        private var free: [AudioQueueBufferRef] = []
        func recycle(_ buffer: AudioQueueBufferRef) { lock.withLock { free.append(buffer) } }
        func take() -> AudioQueueBufferRef? { lock.withLock { free.popLast() } }
    }

    init() throws {
        let code = AudioFileStreamOpen(Unmanaged.passUnretained(self).toOpaque(), { context, file, property, _ in
            guard property == kAudioFileStreamProperty_DataFormat else { return }
            let owner = Unmanaged<SpeechStream>.fromOpaque(context).takeUnretainedValue()
            var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
            if AudioFileStreamGetProperty(file, property, &size, &owner.format) != noErr {
                owner.failure = .invalidAudio
            }
        }, { context, count, packets, bytes, descriptions in
            let owner = Unmanaged<SpeechStream>.fromOpaque(context).takeUnretainedValue()
            owner.enqueue(bytes, count: count, packets: packets, descriptions: descriptions)
        }, kAudioFileMP3Type, &parser)
        guard code == noErr else { throw StreamError.invalidAudio }
    }

    deinit { close() }

    func close() {
        if let parser {
            AudioFileStreamClose(parser)
            self.parser = nil
        }
        if let queue {
            AudioQueueDispose(queue, true)
            self.queue = nil
        }
    }

    var buffered: Bool { secondsQueued > 0 }
    // Byte counts represent very different durations across MP3 bit rates.
    // Start with one second of playable packets, or hand short clips to the file player.
    var readyToStart: Bool { secondsQueued >= 1 }
    var position: Double {
        var timestamp = AudioTimeStamp()
        guard let queue, format.mSampleRate > 0,
              AudioQueueGetCurrentTime(queue, nil, &timestamp, nil) == noErr,
              timestamp.mSampleTime.isFinite else { return 0 }
        return min(secondsQueued, max(0, timestamp.mSampleTime / format.mSampleRate))
    }

    func append(_ chunk: Data) throws {
        guard chunk.count <= Self.limit - data.count else { throw StreamError.tooLarge }
        data.append(chunk)
        try fill()
    }

    func fill() throws {
        guard let parser else { throw CancellationError() }
        let target = position + 12
        while consumed < data.count && secondsQueued < target {
            let count = min(16_384, data.count - consumed)
            let code = data.withUnsafeBytes { raw -> OSStatus in
                guard let base = raw.baseAddress else { return kAudioFileStreamError_InvalidFile }
                return AudioFileStreamParseBytes(parser, UInt32(count), base.advanced(by: consumed), [])
            }
            if let failure { throw failure }
            guard code == noErr else { throw StreamError.invalidAudio }
            consumed += count
        }
    }

    private func enqueue(_ bytes: UnsafeRawPointer, count: UInt32, packets: UInt32,
                         descriptions: UnsafeMutablePointer<AudioStreamPacketDescription>?) {
        guard failure == nil, count > 0, packets > 0 else { return }
        guard format.mSampleRate > 0, format.mFramesPerPacket > 0, count <= 32_768 else {
            failure = .invalidAudio
            return
        }
        if queue == nil {
            let context = Unmanaged.passUnretained(pool).toOpaque()
            let status = AudioQueueNewOutput(&format, { context, _, buffer in
                guard let context else { return }
                Unmanaged<BufferPool>.fromOpaque(context).takeUnretainedValue().recycle(buffer)
            }, context, nil, nil, 0, &queue)
            guard status == noErr, let queue else { failure = .outputUnavailable; return }
            var enabled: UInt32 = 1
            AudioQueueSetProperty(queue, kAudioQueueProperty_EnableTimePitch, &enabled, UInt32(MemoryLayout.size(ofValue: enabled)))
        }
        guard let queue else { return }
        var available = pool.take()
        if available == nil { AudioQueueAllocateBuffer(queue, 32_768, &available) }
        guard let buffer = available else { failure = .outputUnavailable; return }
        buffer.pointee.mAudioData.copyMemory(from: bytes, byteCount: Int(count))
        buffer.pointee.mAudioDataByteSize = count
        guard AudioQueueEnqueueBuffer(queue, buffer, descriptions == nil ? 0 : packets, descriptions) == noErr else {
            failure = .outputUnavailable
            return
        }
        secondsQueued += Double(packets) * Double(format.mFramesPerPacket) / format.mSampleRate
    }

    func start(rate: Double) throws {
        changeRate(rate)
        guard let queue, AudioQueueStart(queue, nil) == noErr else { throw StreamError.outputUnavailable }
    }

    func changeRate(_ rate: Double) {
        if let queue { AudioQueueSetParameter(queue, kAudioQueueParam_PlayRate, Float(rate)) }
    }

    func pause() {
        if let queue { AudioQueuePause(queue) }
    }
}
