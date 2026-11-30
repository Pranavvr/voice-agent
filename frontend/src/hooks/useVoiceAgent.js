import { useState, useRef, useCallback } from 'react';

// Deployed, the ALB serves the page, /api and /ws on one origin. Locally the
// page comes from Vite or Compose nginx and the backend is on :8000.
const isProduction = window.location.protocol === 'https:';
const HTTP_BASE = isProduction ? '' : 'http://localhost:8000';
const WS_BASE = isProduction
  ? `wss://${window.location.host}`
  : 'ws://localhost:8000';

const TOKEN_KEY = 'voice-agent-token';

// Storage can throw (private windows, blocked site data). The token only lets
// a returning visitor keep their history, so losing it is harmless.
const readToken = () => {
  try { return localStorage.getItem(TOKEN_KEY); } catch { return null; }
};
const saveToken = (token) => {
  try { localStorage.setItem(TOKEN_KEY, token); } catch { /* not persisted */ }
};

export const fetchConfig = async () => {
  const res = await fetch(`${HTTP_BASE}/api/config`);
  if (!res.ok) throw new Error('Backend unreachable');
  return res.json();
};

export const useVoiceAgent = () => {
  const [isConnected, setIsConnected] = useState(false);
  const [isRecording, setIsRecording] = useState(false);
  const [transcript, setTranscript] = useState('');
  const [error, setError] = useState('');

  const wsRef = useRef(null);
  const audioContextRef = useRef(null);
  const processorRef = useRef(null);
  const sourceRef = useRef(null);
  const nextPlaybackTimeRef = useRef(0);
  const scheduledSourcesRef = useRef([]); // audio chunks queued for playback (for barge-in)

  // The server issues identity: exchange name (+ passcode) for a signed token,
  // then open the relay with it.
  const connect = useCallback(async ({ name, passcode }) => {
    setError('');
    let token;
    try {
      const res = await fetch(`${HTTP_BASE}/api/session`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, passcode, token: readToken() }),
      });
      if (res.status === 401) { setError('Wrong passcode.'); return; }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      ({ token } = await res.json());
      saveToken(token);
    } catch (err) {
      console.error('Session request failed:', err);
      setError('Could not reach the backend.');
      return;
    }

    const ws = new WebSocket(`${WS_BASE}/ws/chat?token=${encodeURIComponent(token)}`);
    
    ws.onopen = () => {
      console.log('Connected to Voice Backend');
      setIsConnected(true);
    };

    ws.onmessage = async (event) => {
      const data = JSON.parse(event.data);

      if (data.type === 'relay.error') {
        setError(data.message);
      }

      if (data.type === 'relay.session_ended') {
        setError('Demo session time limit reached. Connect again to keep going.');
      }
      
      if (data.type === 'response.created') {
        setTranscript('');
      }

      // Barge-in: the moment the user starts speaking, cut off the bot's queued audio
      if (data.type === 'input_audio_buffer.speech_started') {
        clearScheduledAudio();
      }

      if (data.type === 'response.output_audio_transcript.delta') {
        // Sync text appearance with the audio playback queue
        let delay = 0;
        if (audioContextRef.current) {
           delay = Math.max(0, nextPlaybackTimeRef.current - audioContextRef.current.currentTime);
        }
        setTimeout(() => {
          setTranscript(prev => prev + data.delta);
        }, delay * 1000);
      }
      
      if (data.type === 'response.output_audio.delta') {
        playAudioDelta(data.delta);
      }
    };

    ws.onclose = () => {
      console.log('Disconnected from Voice Backend');
      setIsConnected(false);
      stopRecording();
    };

    wsRef.current = ws;
  }, []);

  const playAudioDelta = (base64Audio) => {
    if (!audioContextRef.current) {
        audioContextRef.current = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
        nextPlaybackTimeRef.current = audioContextRef.current.currentTime;
    }
    
    // Resume context if suspended (browser behavior)
    if (audioContextRef.current.state === 'suspended') {
        audioContextRef.current.resume();
    }

    const binary = atob(base64Audio);
    const len = binary.length;
    const bytes = new Int16Array(len / 2);
    for (let i = 0; i < len; i += 2) {
      bytes[i / 2] = (binary.charCodeAt(i + 1) << 8) | binary.charCodeAt(i);
    }
    
    const float32 = new Float32Array(bytes.length);
    for (let i = 0; i < bytes.length; i++) {
      float32[i] = bytes[i] / 32768;
    }

    const buffer = audioContextRef.current.createBuffer(1, float32.length, 24000);
    buffer.getChannelData(0).set(float32);
    
    const source = audioContextRef.current.createBufferSource();
    source.buffer = buffer;
    source.connect(audioContextRef.current.destination);

    // Track this chunk so barge-in can stop it; drop it from the list once it finishes
    scheduledSourcesRef.current.push(source);
    source.onended = () => {
      scheduledSourcesRef.current = scheduledSourcesRef.current.filter(s => s !== source);
    };

    // Schedule playback
    const startTime = Math.max(nextPlaybackTimeRef.current, audioContextRef.current.currentTime);
    source.start(startTime);

    // Update next playback time (duration = length / sampleRate)
    nextPlaybackTimeRef.current = startTime + buffer.duration;
  };

  // Barge-in: stop every queued/playing audio chunk and reset the playback timeline to "now"
  const clearScheduledAudio = () => {
    scheduledSourcesRef.current.forEach(source => {
      try { source.onended = null; source.stop(); } catch { /* already stopped */ }
    });
    scheduledSourcesRef.current = [];
    if (audioContextRef.current) {
      nextPlaybackTimeRef.current = audioContextRef.current.currentTime;
    }
  };

  const startRecording = async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      audioContextRef.current = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 24000 });
      sourceRef.current = audioContextRef.current.createMediaStreamSource(stream);
      
      // Simple processor for demo purposes
      // In production, AudioWorklet is preferred
      processorRef.current = audioContextRef.current.createScriptProcessor(4096, 1, 1);
      
      processorRef.current.onaudioprocess = (e) => {
        if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
          const inputData = e.inputBuffer.getChannelData(0);
          const pcmData = new Int16Array(inputData.length);
          for (let i = 0; i < inputData.length; i++) {
            pcmData[i] = Math.max(-1, Math.min(1, inputData[i])) * 0x7FFF;
          }
          
          const base64 = btoa(String.fromCharCode(...new Uint8Array(pcmData.buffer)));
          wsRef.current.send(JSON.stringify({
            type: 'input_audio_buffer.append',
            audio: base64
          }));
        }
      };

      sourceRef.current.connect(processorRef.current);
      processorRef.current.connect(audioContextRef.current.destination);
      setIsRecording(true);
    } catch (err) {
      console.error('Error accessing microphone:', err);
    }
  };

  const stopRecording = () => {
    if (processorRef.current) {
      processorRef.current.disconnect();
      sourceRef.current.disconnect();
    }
    setIsRecording(false);
  };

  const disconnect = () => {
    if (wsRef.current) {
      wsRef.current.close();
    }
    if (audioContextRef.current) {
      audioContextRef.current.close();
      audioContextRef.current = null;
      nextPlaybackTimeRef.current = 0;
    }
  };

  return { isConnected, isRecording, transcript, error, connect, disconnect, startRecording, stopRecording };
};
