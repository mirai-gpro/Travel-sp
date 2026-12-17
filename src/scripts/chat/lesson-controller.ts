

// src/scripts/chat/lesson-controller.ts
// 会話レッスン・モード用コントローラ（concierge-controller.tsベースに移植）
// アバター + A2Eリップシンク搭載、ショップ検索・予約機能を除外
import { CoreController } from './core-controller';
import { AudioManager } from './audio-manager';
import { isUika133kMode } from './uika-133k-mode';

declare const io: any;

export class LessonController extends CoreController {
  // ★ LAMAvatar コントローラー参照（仕様書08 セクション7.1）
  private lamAvatarController: any = null;

  constructor(container: HTMLElement, apiBase: string) {
    super(container, apiBase);

    // ★レッスンモード用のAudioManagerを6.5秒設定で再初期化
    this.audioManager = new AudioManager(8000);

    // レッスンモードに設定
    this.currentMode = 'lesson';
    this.init();
  }

  // 初期化プロセスをオーバーライド
  protected async init() {
    // 親クラスの初期化を実行
    await super.init();

    // レッスン固有の要素とイベントを追加
    const query = (sel: string) => this.container.querySelector(sel) as HTMLElement;
    this.els.avatarContainer = query('.avatar-container');
    this.els.avatarImage = query('#avatarImage') as HTMLImageElement;
    this.els.modeSwitch = query('#modeSwitch') as HTMLInputElement;

    // 相手先言語ラベルのi18n対応
    const targetLangLabel = this.container.querySelector('#targetLangLabel');
    if (targetLangLabel) {
      targetLangLabel.textContent = this.t('targetLanguageLabel');
    }

    // モードスイッチのイベントリスナー追加
    if (this.els.modeSwitch) {
      this.els.modeSwitch.addEventListener('change', () => {
        this.toggleMode();
      });
    }

    // ★ LAMAvatar連携初期化（仕様書08 セクション7.1）
    this.linkLamAvatar();
  }

  // ★ LAMAvatarにLiveAudioManagerをバインド（仕様書08 セクション7.1）
  private async linkLamAvatar(): Promise<void> {
    const controller = (window as any).__lamAvatarController;
    if (controller) {
      this.lamAvatarController = controller;
      // ★ アバターが実際に画面へ描画された時点（AVATAR_VISIBLE）で再生の保留を解除する。
      //   initialize() より前に購読するので、描画が先に成立しても取りこぼさない。
      const avatarVisible = new Promise<void>((resolve) => {
        if (controller.lamManager?.isAvatarVisible?.()) { resolve(); return; }
        document.addEventListener('avatar:visible', () => resolve(), { once: true });
      });
      try {
        await controller.initialize(this.liveAudioManager);
        console.log('[LessonController] LAMAvatar連携完了');
        // 3D アバターの初期化に失敗した場合（静止画表示）は待たない。
        if (controller.isInitialized) {
          await avatarVisible;
          console.log('[LessonController] AVATAR_VISIBLE 受信');
        }
      } catch (e) {
        console.error('[LessonController] LAMAvatar連携エラー:', e);
      }
    } else {
      console.warn('[LessonController] LAMAvatarController が見つかりません');
    }
    // ★ 連携の成否を問わず、ここで保留を解除する。
    this.releaseStartupPlaybackHold();
  }

  /**
   * UIKA 133K のときだけ、Live 開始前にアバターの初期化完了を待つ。
   *
   * 通常 LAM では即 return するので既存の起動順序は変わらない。
   * UIKA では LAMAvatarController.initialize() が renderer ロードと
   * 初期 morph warm-up (window.__uikaStatus) の完了まで待つ。
   */
  private async prepareUikaAvatarBeforeLive(): Promise<void> {
    if (!isUika133kMode()) return;

    const controller = (window as any).__lamAvatarController;
    if (!controller) {
      throw new Error('UIKA: LAMAvatarController が見つかりません');
    }
    this.lamAvatarController = controller;

    console.log('[UIKA INIT] avatar preparation before Live start');
    await controller.initialize(this.liveAudioManager);
    console.log('[UIKA INIT] avatar READY; Live start permitted');
  }

  // ========================================
  // 🎯 セッション初期化をオーバーライド（LiveAPI統一）
  // ========================================
  protected async initializeSession() {
    try {
      // UIKA 133K のみ: renderer + 初期 morph warm-up 完了まで Live を開始しない
      await this.prepareUikaAvatarBeforeLive();

      if (this.sessionId) {
        try {
          await fetch(`${this.apiBase}/api/session/end`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ session_id: this.sessionId })
          });
        } catch (e) {}
      }

      // 1. REST APIでsession_id取得（user_id付き）
      const userId = this.getUserId();

      const tStart0 = performance.now();
      const res = await fetch(`${this.apiBase}/api/session/start`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          user_info: {
            user_id: userId,
            // 英会話レッスン Phase 1: 論理レッスンID（タブ単位）と学習記憶の所有鍵
            lesson_id: this.readStorage(sessionStorage, LessonController.LESSON_ID_KEY),
            lesson_key: this.readStorage(localStorage, LessonController.LESSON_KEY_KEY)
          },
          language: this.currentLanguage,
          mode: 'lesson'
        })
      });
      const data = await res.json();
      // 起動高速化の計測ログ（動作は変えない）
      console.log('[StartupTiming] session_start', JSON.stringify({
        ms: Math.round(performance.now() - tStart0), done_at_ms: Math.round(performance.now()),
        memory_status: data?.lesson?.memory_status }));
      this.sessionId = data.session_id;
      this.applyLessonStart(data.lesson);

      // 2. UIを有効化
      this.els.userInput.disabled = false;
      this.els.sendBtn.disabled = false;
      this.els.micBtn.disabled = false;
      this.els.speakerBtn.disabled = false;
      this.els.speakerBtn.classList.remove('disabled');

      // 3. ★ LiveAPIで初期挨拶を開始
      await this.startLiveMode();

    } catch (e) {
      console.error('[Session] Initialization error:', e);
    }
  }

  // ========================================
  // 🔧 Socket.IOの初期化をオーバーライド
  // ========================================
  protected initSocket() {
    // ★ 親クラスのinitSocket()を呼んでLiveAPIリスナーも登録
    super.initSocket();

    // 英会話レッスン Phase 1: 学習記憶の取得状況（障害を隠さない）
    this.socket.on('lesson_memory_status', (data: any) => {
      const status = data?.status;
      console.log('[LessonMemory] status:', status);
      if (status === 'error' || status === 'denied') {
        this.addMessage('system', status === 'error'
          ? '学習記録を読み込めませんでした。今回のレッスンでは過去の記録を参照できません。'
          : 'この端末からは学習記録にアクセスできません。過去の記録は参照できず、今回の記録も保存されません。');
      }
    });

    // 英会話レッスン: 講師の発話の書き起こしは画面に出さない（耳で聞いて理解する練習のため）。
    // 画面に出すのは、講師（LLM）が show_on_screen で選んだ内容だけ（lesson_display）。
    // 例外: Live の接続ごとに、講師の最初の発話（あいさつ・再開の一言）だけは書き起こしを表示する。
    // 起動時はソフトリセットが2回走り、2回目の接続ではあいさつが省かれて greeting_done が先に届くため、
    // 終わりの合図は greeting_done ではなく、最初の turn_complete にする。
    this.socket.on('live_ready', () => {
      this.showGreetingTranscript = true;
      console.log('[StartupTiming] live_ready', JSON.stringify({ at_ms: Math.round(performance.now()) }));
    });
    this.socket.on('turn_complete', () => { this.showGreetingTranscript = false; });
    this.socket.off('ai_transcript');
    this.socket.on('ai_transcript', (data: any) => {
      if (!this.isLiveMode) return;
      if (!data?.text) return;
      this.aiTranscriptBuffer += data.text;
      // 最初の発話は伏せずに表示、それ以降は伏せ字（タップで表示）
      this.renderAiTranscript(!this.showGreetingTranscript);
    });
    this.socket.on('lesson_display', (data: any) => {
      if (!data?.text) return;
      this.addLessonCard(String(data.text), data.meaning ? String(data.meaning) : '');
    });

    // レッスン版のtranscriptハンドラを上書き
    this.socket.off('transcript');
    this.socket.on('transcript', (data: any) => {
      const { text, is_final } = data;
      if (this.isAISpeaking) return;
      if (is_final) {
        this.handleStreamingSTTComplete(text);
        this.currentAISpeech = "";
      } else {
        this.els.userInput.value = text;
      }
    });
  }

  // アバターアニメーション制御
  protected async speakTextGCP(text: string, stopPrevious: boolean = true, autoRestartMic: boolean = false, skipAudio: boolean = false) {
    if (skipAudio || !this.isTTSEnabled || !text) return Promise.resolve();

    if (stopPrevious) {
      this.ttsPlayer.pause();
    }

    // アバターアニメーションを開始
    if (this.els.avatarContainer) {
      this.els.avatarContainer.classList.add('speaking');
    }
    if (this.lamAvatarController) {
      this.lamAvatarController.onSpeakingStart();
    }

    // 親クラスのTTS処理を実行
    await super.speakTextGCP(text, stopPrevious, autoRestartMic, skipAudio);

    // アバターアニメーションを停止
    this.stopAvatarAnimation();
  }

  // アバターアニメーション停止
  private stopAvatarAnimation() {
    if (this.els.avatarContainer) {
      this.els.avatarContainer.classList.remove('speaking');
    }
    if (this.lamAvatarController) {
      this.lamAvatarController.onSpeakingEnd();
    }
  }

  // ========================================
  // 🎯 UI言語更新をオーバーライド(挨拶文をレッスン用に)
  // ========================================
  protected updateUILanguage() {
    // ✅ バックエンドからの長期記憶対応済み挨拶を保持
    const initialMessage = this.els.chatArea.querySelector('.message.assistant[data-initial="true"] .message-text');
    const savedGreeting = initialMessage?.textContent;

    // 親クラスのupdateUILanguageを実行（UIラベル等を更新）
    super.updateUILanguage();

    // ✅ 長期記憶対応済み挨拶を復元
    if (initialMessage && savedGreeting) {
      initialMessage.textContent = savedGreeting;
    }

    // ✅ ページタイトルをレッスン用に設定
    const pageTitle = document.getElementById('pageTitle');
    if (pageTitle) {
      pageTitle.innerHTML = `<img src="/pwa-152x152.png" alt="Logo" class="app-logo" /> ${this.t('pageTitleLesson')}`;
    }

    // ✅ 相手先言語ラベルを更新
    const targetLangLabel = this.container.querySelector('#targetLangLabel');
    if (targetLangLabel) {
      targetLangLabel.textContent = this.t('targetLanguageLabel');
    }
  }

  // モード切り替え処理 - コンシェルジュモードへページ遷移
  // ========================================
  // 英会話レッスン Phase 1: 論理レッスンIDと学習記憶の所有鍵
  // ========================================
  private static readonly LESSON_ID_KEY = 'travel_lesson_id';         // sessionStorage（タブ単位）
  private static readonly LESSON_KEY_KEY = 'travel_lesson_memory_key'; // localStorage（user_id と同じ端末単位）

  private readStorage(storage: Storage, key: string): string | null {
    try { return storage.getItem(key); } catch (e) { return null; }
  }

  private writeStorage(storage: Storage, key: string, value: string | null) {
    try {
      if (value === null) storage.removeItem(key); else storage.setItem(key, value);
    } catch (e) {
      console.error('[LessonMemory] storage error:', e);
    }
  }

  private showGreetingTranscript = false;

  // 講師の発話の書き起こし（core の表示と同じ要素・クラス。turn_complete で core が確定する）。文字として描画する
  // masked: 伏せ字（ぼかし）で表示し、タップした時だけ読めるようにする（聞き取りの練習のため）
  private renderAiTranscript(masked: boolean) {
    let el = this.els.chatArea.querySelector('.message.assistant.live-streaming') as HTMLElement | null;
    if (!el) {
      el = document.createElement('div');
      el.className = 'message assistant live-streaming';
      if (masked) {
        el.classList.add('lesson-masked');
        el.style.cursor = 'pointer';
        el.title = 'タップで表示';
        el.addEventListener('click', () => {
          el!.classList.remove('lesson-masked');
          const t = el!.querySelector('.message-text') as HTMLElement | null;
          if (t) { t.style.filter = ''; t.style.userSelect = ''; }
          const hint = el!.querySelector('.lesson-mask-hint');
          if (hint) hint.remove();
        });
      }
      const avatar = document.createElement('div');
      avatar.className = 'message-avatar';
      avatar.textContent = '🍽';
      const content = document.createElement('div');
      content.className = 'message-content';
      const text = document.createElement('span');
      text.className = 'message-text';
      content.appendChild(text);
      if (masked) {
        text.style.filter = 'blur(6px)';
        text.style.userSelect = 'none';
        const hint = document.createElement('div');
        hint.className = 'lesson-mask-hint';
        hint.style.fontSize = '0.75em';
        hint.style.opacity = '0.6';
        hint.style.marginTop = '2px';
        hint.textContent = 'タップで表示';
        content.appendChild(hint);
      }
      el.appendChild(avatar);
      el.appendChild(content);
      this.els.chatArea.appendChild(el);
    }
    const textEl = el.querySelector('.message-text');
    if (textEl) textEl.textContent = this.aiTranscriptBuffer;
    this.els.chatArea.scrollTop = this.els.chatArea.scrollHeight;
  }

  // 講師が画面に出すと決めた内容のカード（LLM の出力なので HTML として扱わず、文字として表示する）
  private addLessonCard(text: string, meaning: string) {
    const div = document.createElement('div');
    div.className = 'message assistant lesson-card';
    const avatar = document.createElement('div');
    avatar.className = 'message-avatar';
    avatar.textContent = '📝';
    const content = document.createElement('div');
    content.className = 'message-content';
    const main = document.createElement('span');
    main.className = 'message-text';
    main.textContent = text;
    content.appendChild(main);
    if (meaning) {
      const sub = document.createElement('div');
      sub.className = 'lesson-card-meaning';
      sub.style.fontSize = '0.85em';
      sub.style.opacity = '0.75';
      sub.style.marginTop = '4px';
      sub.textContent = meaning;
      content.appendChild(sub);
    }
    div.appendChild(avatar);
    div.appendChild(content);
    this.els.chatArea.appendChild(div);
    this.els.chatArea.scrollTop = this.els.chatArea.scrollHeight;
  }

  private applyLessonStart(lesson: any) {
    if (!lesson) return;
    if (lesson.lesson_key) this.writeStorage(localStorage, LessonController.LESSON_KEY_KEY, lesson.lesson_key);
    if (lesson.lesson_id) this.writeStorage(sessionStorage, LessonController.LESSON_ID_KEY, lesson.lesson_id);
    console.log('[LessonMemory] lesson start:', lesson.memory_status, lesson.lesson_id || '');
  }

  private async endLesson() {
    const lessonId = this.readStorage(sessionStorage, LessonController.LESSON_ID_KEY);
    if (!lessonId) return;
    this.writeStorage(sessionStorage, LessonController.LESSON_ID_KEY, null);
    try {
      const res = await fetch(`${this.apiBase}/api/lesson/end`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        keepalive: true,
        body: JSON.stringify({
          user_id: this.getUserId(),
          lesson_id: lessonId,
          lesson_key: this.readStorage(localStorage, LessonController.LESSON_KEY_KEY)
        })
      });
      console.log('[LessonMemory] lesson end:', res.status);
    } catch (e) {
      // 送れなくても発話はサーバーに残り、次回のレッスン開始時に記録が作られる
      console.error('[LessonMemory] lesson end error:', e);
    }
  }

  private async toggleMode() {
    const isChecked = (this.els.modeSwitch as HTMLInputElement)?.checked;
    if (isChecked) {
      // 英会話レッスン Phase 1: モード切替はレッスン終了。メモ作成をサーバーに依頼してから移動する
      await this.endLesson();
      // コンシェルジュモードへページ遷移
      console.log('[LessonController] Switching to Concierge mode...');
      window.location.href = '/concierge';
    }
    // レッスンモードは既に現在のページなので何もしない
  }

  // すべての活動を停止(アバターアニメーションも含む)
  protected stopAllActivities() {
    super.stopAllActivities();
    this.stopAvatarAnimation();
    // ★ LAMAvatar フレームバッファクリア
    if (this.lamAvatarController) {
      this.lamAvatarController.resetExpression();
    }
  }

  // ========================================
  // 🎯 レッスンモード専用: 音声入力完了時の処理
  // ========================================
  protected async handleStreamingSTTComplete(transcript: string) {
    this.stopStreamingSTT();

    if ('mediaSession' in navigator) {
      try { navigator.mediaSession.playbackState = 'playing'; } catch (e) {}
    }

    this.els.voiceStatus.innerHTML = this.t('voiceStatusComplete');
    this.els.voiceStatus.className = 'voice-status';

    // オウム返し判定(エコーバック防止)
    const normTranscript = this.normalizeText(transcript);
    if (this.isSemanticEcho(normTranscript, this.lastAISpeech)) {
        this.els.voiceStatus.innerHTML = this.t('voiceStatusStopped');
        this.els.voiceStatus.className = 'voice-status stopped';
        this.lastAISpeech = '';
        return;
    }

    this.els.userInput.value = transcript;
    // ユーザー発話はチャット欄に非表示（lessonモード）

    // 短すぎる入力チェック
    const textLength = transcript.trim().replace(/\s+/g, '').length;
    if (textLength < 2) {
        const msg = this.t('shortMsgWarning');
        this.addMessage('assistant', msg);
        if (this.isTTSEnabled && this.isUserInteracted) {
          await this.speakTextGCP(msg, true);
        } else {
          await new Promise(r => setTimeout(r, 2000));
        }
        this.els.userInput.value = '';
        this.els.voiceStatus.innerHTML = this.t('voiceStatusStopped');
        this.els.voiceStatus.className = 'voice-status stopped';
        return;
    }

    // ✅ 即答を「はい」だけに簡略化
    const ackText = this.t('ackYes');
    const preGeneratedAudio = this.preGeneratedAcks.get(ackText);

    // 即答を再生
    let firstAckPromise: Promise<void> | null = null;
    if (preGeneratedAudio && this.isTTSEnabled && this.isUserInteracted) {
      firstAckPromise = new Promise<void>((resolve) => {
        this.lastAISpeech = this.normalizeText(ackText);
        this.ttsPlayer.src = `data:audio/mp3;base64,${preGeneratedAudio}`;
        this.ttsPlayer.onended = () => resolve();
        this.ttsPlayer.play().catch(_e => resolve());
      });
    } else if (this.isTTSEnabled) {
      firstAckPromise = this.speakTextGCP(ackText, false);
    }

    this.addMessage('assistant', ackText);

    // すぐにLLMへ送信
    (async () => {
      try {
        if (firstAckPromise) await firstAckPromise;

        if (this.els.userInput.value.trim()) {
          this.isFromVoiceInput = true;
          this.sendMessage();
        }
      } catch (_error) {
        if (this.els.userInput.value.trim()) {
          this.isFromVoiceInput = true;
          this.sendMessage();
        }
      }
    })();

    this.els.voiceStatus.innerHTML = this.t('voiceStatusStopped');
    this.els.voiceStatus.className = 'voice-status stopped';
  }

  // ========================================
  // 🎯 レッスンモード専用: メッセージ送信処理
  // （ショップ検索・予約ロジックを除外したシンプル版）
  // ========================================
  protected async sendMessage() {
    let firstAckPromise: Promise<void> | null = null;
    this.unlockAudioParams();
    const message = this.els.userInput.value.trim();
    if (!message || this.isProcessing) return;

    const currentSessionId = this.sessionId;
    const isTextInput = !this.isFromVoiceInput;

    this.isProcessing = true;
    this.els.sendBtn.disabled = true;
    this.els.micBtn.disabled = true;
    this.els.userInput.disabled = true;

    // テキスト入力時の即答処理
    if (!this.isFromVoiceInput) {
      this.addMessage('user', message);
      const textLength = message.trim().replace(/\s+/g, '').length;
      if (textLength < 2) {
           const msg = this.t('shortMsgWarning');
           this.addMessage('assistant', msg);
           if (this.isTTSEnabled && this.isUserInteracted) await this.speakTextGCP(msg, true);
           this.resetInputState();
           return;
      }

      this.els.userInput.value = '';

      const ackText = this.t('ackYes');
      this.currentAISpeech = ackText;
      this.addMessage('assistant', ackText);

      if (this.isTTSEnabled && !isTextInput) {
        try {
          const preGeneratedAudio = this.preGeneratedAcks.get(ackText);
          if (preGeneratedAudio && this.isUserInteracted) {
            firstAckPromise = new Promise<void>((resolve) => {
              this.lastAISpeech = this.normalizeText(ackText);
              this.ttsPlayer.src = `data:audio/mp3;base64,${preGeneratedAudio}`;
              this.ttsPlayer.onended = () => resolve();
              this.ttsPlayer.play().catch(_e => resolve());
            });
          } else {
            firstAckPromise = this.speakTextGCP(ackText, false);
          }
        } catch (_e) {}
      }
      if (firstAckPromise) await firstAckPromise;
    }

    this.isFromVoiceInput = false;

    // 待機アニメーション
    if (this.waitOverlayTimer) clearTimeout(this.waitOverlayTimer);
    let responseReceived = false;

    this.waitOverlayTimer = window.setTimeout(() => {
      if (!responseReceived) {
        this.showWaitOverlay();
      }
    }, 6500);

    try {
      const response = await fetch(`${this.apiBase}/api/chat`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: currentSessionId,
          message: message,
          stage: this.currentStage,
          language: this.currentLanguage,
          mode: this.currentMode
        })
      });
      const data = await response.json();

      responseReceived = true;

      if (this.sessionId !== currentSessionId) return;

      if (this.waitOverlayTimer) {
        clearTimeout(this.waitOverlayTimer);
        this.waitOverlayTimer = null;
      }
      this.hideWaitOverlay();
      this.currentAISpeech = data.response;
      this.addMessage('assistant', data.response, data.summary);

      if (!isTextInput && this.isTTSEnabled) {
        this.stopCurrentAudio();
      }

      // レッスンモード: ショップ検索なし、シンプルにTTS再生
      if (data.response) {
        await this.speakTextGCP(data.response, true, false, isTextInput);
      }
    } catch (error) {
      console.error('送信エラー:', error);
      this.hideWaitOverlay();
      this.showError('メッセージの送信に失敗しました。');
    } finally {
      this.resetInputState();
      this.els.userInput.blur();
    }
  }

}
