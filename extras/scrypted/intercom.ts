// Two-way audio for Apple Home through Scrypted: adds "Intercom" to a camera, so the
// Home app shows its microphone button. Your voice goes to a go2rtc stream whose
// source is extras/go2rtc/hp7_talk.py, and from there to the doorbell's speaker.
//
// Install: Scrypted > Plugins > Scripts > New script, paste this file, save, then
// enable "Intercom" on the doorbell camera (its extensions) and restart the HomeKit
// plugin once. The camera's username and password settings are used for go2rtc's API.
const net = require('net'), http = require('http'), { spawn } = require('child_process');
const GO2RTC = { host: '127.0.0.1', port: 1984 };  // where go2rtc's API listens
const STREAM = 'doorbell_talk';                    // the go2rtc stream that runs hp7_talk.py

// WAV header for A-law 8 kHz mono of unknown length, so go2rtc recognises the audio at once.
function wavHeader() {
    const b = Buffer.alloc(44);
    b.write('RIFF', 0); b.writeUInt32LE(0xFFFFFFFF, 4); b.write('WAVEfmt ', 8); b.writeUInt32LE(16, 16);
    b.writeUInt16LE(6, 20); b.writeUInt16LE(1, 22); b.writeUInt32LE(8000, 24); b.writeUInt32LE(8000, 28);
    b.writeUInt16LE(1, 32); b.writeUInt16LE(8, 34); b.write('data', 36); b.writeUInt32LE(0xFFFFFFFF, 40);
    return b;
}

class DoorbellIntercom extends MixinDeviceBase<any> {
    call: any;

    async startIntercom(media: any) {
        await this.stopIntercom();
        const call: any = this.call = { done: false };
        const input = await mediaManager.convertMediaObjectToJSON<any>(media, ScryptedMimeTypes.FFmpegInput);
        const settings: any[] = await this.mixinDevice.getSettings();
        const value = (key: string) => settings.find(s => s.key === key)?.value || '';
        const ffmpeg = await mediaManager.getFFmpegPath();
        if (call.done) return;

        // go2rtc connects to this one-shot TCP server and plays what it reads into the stream.
        call.server = net.createServer((socket: any) => {
            call.server.close(); call.socket = socket;
            socket.on('error', () => this.end(call)); socket.on('close', () => this.end(call));
            socket.write(wavHeader());
            call.cp = spawn(ffmpeg, ['-hide_banner', '-v', 'error', ...input.inputArguments, '-vn', '-c:a', 'pcm_alaw',
                '-ar', '8000', '-ac', '1', '-flush_packets', '1', '-f', 'alaw', 'pipe:1'], { stdio: ['ignore', 'pipe', 'pipe'] });
            call.cp.stdout.pipe(socket);
            call.cp.stderr.on('data', (d: any) => this.console.log('ffmpeg:', String(d).slice(0, 300)));
            call.cp.on('error', (e: any) => { this.console.error('ffmpeg', e.message); this.end(call); });
            call.cp.on('exit', () => this.end(call));
        });
        call.server.on('error', (e: any) => { this.console.error('server', e.message); this.end(call); });
        await new Promise<void>(ok => call.server.listen(0, '127.0.0.1', () => ok()));
        const src = encodeURIComponent(`tcp://127.0.0.1:${call.server.address().port}`);
        const status = await new Promise<number>((ok, fail) => {
            const r = http.request({ ...GO2RTC, method: 'POST', path: `/api/streams?dst=${STREAM}&src=${src}`,
                auth: `${value('username')}:${value('password')}`, timeout: 10000 }, (res: any) => { res.resume(); ok(res.statusCode); });
            r.on('timeout', () => r.destroy(new Error('go2rtc does not answer'))); r.on('error', fail); r.end();
        }).catch(e => { this.end(call); throw e; });
        if (status !== 200) { this.end(call); throw new Error(`go2rtc answered ${status}`); }
        this.console.log('talking');
    }

    async stopIntercom() {
        if (this.call) this.end(this.call);
        this.call = undefined;
    }

    end(call: any) {
        if (call.done) return;
        call.done = true;
        call.cp?.kill('SIGKILL'); call.socket?.destroy(); call.server?.close();
        this.console.log('call ended');
    }

    async release() { await this.stopIntercom(); }
}

export default class DoorbellIntercomProvider extends ScryptedDeviceBase {
    async canMixin(type: any, interfaces: string[]) {
        return interfaces.includes(ScryptedInterface.VideoCamera) && interfaces.includes(ScryptedInterface.Settings)
            && (type === ScryptedDeviceType.Doorbell || type === ScryptedDeviceType.Camera) ? [ScryptedInterface.Intercom] : null;
    }
    async getMixin(mixinDevice: any, mixinDeviceInterfaces: any, mixinDeviceState: any) {
        return new DoorbellIntercom({ mixinDevice, mixinDeviceInterfaces, mixinDeviceState, mixinProviderNativeId: this.nativeId } as any);
    }
    async releaseMixin(id: string, mixinDevice: any) { await mixinDevice.release(); }
}
