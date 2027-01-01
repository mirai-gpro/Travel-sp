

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

    // 英会話レッスン: 学習情報の表示（Phase 2 改訂）
    this.initLearningPanel();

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

    // 英会話レッスン（Phase 2 改訂）: 講師とユーザーの発話本文はチャット欄に出し、
    // レベル確認・復習の練習・レッスンの練習の段階では既定でぼかす（CSS の見た目だけ。本文は消さない）。
    // 段階は講師（LLM）が update_lesson_ui で知らせる（文字列の照合では判定しない）。
    this.socket.on('live_ready', () => {
      console.log('[StartupTiming] live_ready', JSON.stringify({ at_ms: Math.round(performance.now()) }));
    });
    this.socket.off('ai_transcript');
    this.socket.on('ai_transcript', (data: any) => {
      if (!this.isLiveMode) return;
      if (!data?.text) return;
      this.finishUserBubble();
      this.aiTranscriptBuffer += data.text;
      this.renderAiTranscript();
    });
    // ユーザーの発話の書き起こし（core が userTranscriptBuffer に足した後に呼ばれる）
    this.socket.on('user_transcript', () => {
      if (!this.isLiveMode) return;
      this.renderUserTranscript();
    });
    this.socket.on('turn_complete', () => { this.finishUserBubble(); });
    this.socket.on('lesson_ui_snapshot', (data: any) => this.onLessonUiSnapshot(data));
    this.socket.on('lesson_ui_update', (data: any) => this.onLessonUiUpdate(data));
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

  // 講師の発話の書き起こし（core の表示と同じ要素・クラス。turn_complete で core が確定する）。文字として描画する
  private renderAiTranscript() {
    let el = this.els.chatArea.querySelector('.message.assistant.live-streaming') as HTMLElement | null;
    if (!el) {
      el = this.createBubble('assistant', '🍽');
      el.classList.add('live-streaming');
      this.els.chatArea.appendChild(el);
    }
    const textEl = el.querySelector('.message-text');
    if (textEl) textEl.textContent = this.aiTranscriptBuffer;
    this.els.chatArea.scrollTop = this.els.chatArea.scrollHeight;
  }

  // ユーザーの発話の書き起こし（Live の入力の文字起こし。既存の経路で届いた文字をそのまま表示するだけ）
  private renderUserTranscript() {
    const text = (this.userTranscriptBuffer || '').trim();
    if (!text) return;
    let el = this.els.chatArea.querySelector('.message.user.lp-user-streaming') as HTMLElement | null;
    if (!el) {
      el = this.createBubble('user', '👤');
      el.classList.add('lp-user-streaming');
      this.els.chatArea.appendChild(el);
    }
    const textEl = el.querySelector('.message-text');
    if (textEl) textEl.textContent = text;
    this.els.chatArea.scrollTop = this.els.chatArea.scrollHeight;
  }

  private finishUserBubble() {
    const el = this.els.chatArea.querySelector('.message.user.lp-user-streaming');
    if (el) el.classList.remove('lp-user-streaming');
  }

  private createBubble(role: string, icon: string): HTMLElement {
    const div = document.createElement('div');
    div.className = `message ${role}`;
    const avatar = document.createElement('div');
    avatar.className = 'message-avatar';
    avatar.textContent = icon;
    const content = document.createElement('div');
    content.className = 'message-content';
    const text = document.createElement('span');
    text.className = 'message-text';
    content.appendChild(text);
    div.appendChild(avatar);
    div.appendChild(content);
    return div;
  }

  // レッスン画面では、チャット欄のメッセージを HTML として扱わず文字として表示する
  protected addMessage(role: string, text: string, summary: string | null = null, isInitial: boolean = false) {
    const div = this.createBubble(role, role === 'assistant' ? '🍽' : '👤');
    if (isInitial) div.setAttribute('data-initial', 'true');
    const t = div.querySelector('.message-text');
    if (t) t.textContent = text;
    this.els.chatArea.appendChild(div);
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
    this.lpSetLesson(lesson.lesson_id || null);
  }

  // 戻り値: 終了を受け付けた lesson_id（202）。受け付けられなかった時は null
  private async endLesson(): Promise<string | null> {
    const lessonId = this.readStorage(sessionStorage, LessonController.LESSON_ID_KEY);
    if (!lessonId) return null;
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
      return res.status === 202 ? lessonId : null;
    } catch (e) {
      // 送れなくても発話はサーバーに残り、次回のレッスン開始時に記録が作られる
      console.error('[LessonMemory] lesson end error:', e);
      return null;
    }
  }

  private async toggleMode() {
    const isChecked = (this.els.modeSwitch as HTMLInputElement)?.checked;
    if (isChecked) {
      // 英会話レッスン Phase 1: モード切替はレッスン終了。メモ作成をサーバーに依頼してから移動する
      this.lpCancelResultPoll();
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


  // ========================================
  // 英会話レッスン Phase 2 改訂: 画面上部の学習情報・チャット本文のぼかし・終了時の成果
  //   - 教育上の判断はしない。サーバーの保存済み記録（lesson_ui_snapshot）と、講師（LLM）が
  //     update_lesson_ui で知らせた段階・合意した目標を表示するだけ。
  //   - LLM の文字列はすべて textContent で表示する。
  // ========================================
  private static readonly LP_PHASES = ['purpose', 'goal', 'assessment', 'result', 'review', 'review_practice', 'lesson', 'reflection'];
  private static readonly LP_BLUR_PHASES = ['assessment', 'review_practice', 'lesson'];
  private static readonly LP_ONBOARD = ['purpose', 'goal', 'assessment', 'result'];
  private static readonly LP_POLL_DELAYS_MS = [1000, 2000, 4000, 8000, 8000, 8000, 8000, 8000, 8000];  // 合計 55 秒

  private lpEl: HTMLElement | null = null;
  private lpPlanOverlay: HTMLElement | null = null;
  private lpPlanSheet: HTMLElement | null = null;
  private lpVisibilityBar: HTMLElement | null = null;
  private lpTextToggle: HTMLButtonElement | null = null;
  private lpPlanOpener: HTMLElement | null = null;

  private lpLessonId: string | null = null;        // 表示している論理レッスン
  private lpMemoryStatus: string | null = null;
  private lpIsFirst = false;
  private lpLearner: any = null;                   // 保存済みの確定値（サーバーの投影）
  private lpPhase: string | null = null;           // 講師が知らせた段階
  private lpLiveGoal: string | null = null;        // 講師が知らせた合意済みの目標（暫定）
  private lpLiveLevel: number | null = null;       // 講師が知らせた暫定レベル
  private lpFocus: string | null = null;
  private lpPlanItems: string[] | null = null;     // 初回に共有した暫定の到達項目
  private lpConn: string | null = null;            // 現在の Live 接続
  private lpOldConns = new Set<string>();          // 以前の接続（遅れて届いた通知は捨てる）
  private lpSeq = 0;
  private lpTextShown = false;                     // 本人が「文字を表示」を選んだか（段階が変わると既定に戻す）
  private lpEnded = false;
  private lpPollTimer: number | null = null;
  private lpPollToken = 0;

  private tx(key: string, ...args: any[]): string {
    const v = this.t(key, ...args);
    return v === key ? '' : v;
  }

  private initLearningPanel() {
    this.lpEl = this.container.querySelector('#lpContext');
    this.lpPlanOverlay = this.container.querySelector('#lpPlanOverlay');
    this.lpPlanSheet = this.container.querySelector('#lpPlanSheet');
    this.lpVisibilityBar = this.container.querySelector('#lpChatVisibility');
    this.lpTextToggle = this.container.querySelector('#lpTextToggle');
    this.lpTextToggle?.addEventListener('click', () => {
      this.lpTextShown = !this.lpTextShown;
      this.lpApplyBlur();
    });
    this.lpPlanOverlay?.addEventListener('click', (e) => { if (e.target === this.lpPlanOverlay) this.lpClosePlan(); });
    this.lpPlanOverlay?.addEventListener('keydown', (e: KeyboardEvent) => {
      if (e.key === 'Escape') this.lpClosePlan();
      if (e.key === 'Tab') this.lpTrapFocus(e);
    });
    window.addEventListener('pagehide', () => this.lpCancelResultPoll());
    this.lpRender();
  }

  // 論理レッスンが変わった時だけ、講師が知らせた暫定の表示を消す（同じレッスンの再接続では消さない）
  private lpSetLesson(lessonId: string | null) {
    if (lessonId === this.lpLessonId) return;
    this.lpLessonId = lessonId;
    this.lpPhase = null;
    this.lpLiveGoal = null;
    this.lpLiveLevel = null;
    this.lpFocus = null;
    this.lpPlanItems = null;
    this.lpSeq = 0;
    this.lpTextShown = false;
    this.lpRender();
  }

  private onLessonUiSnapshot(data: any) {
    if (!data || typeof data !== 'object') return;
    const current = this.readStorage(sessionStorage, LessonController.LESSON_ID_KEY);
    const lid = typeof data.lesson_id === 'string' ? data.lesson_id : null;
    if (lid && current && lid !== current) { console.warn('[LessonUI] 別レッスンの snapshot を破棄'); return; }
    if (this.lpEnded) return;
    this.lpSetLesson(lid);
    if (typeof data.conn === 'string' && data.conn !== this.lpConn) {
      if (this.lpConn) this.lpOldConns.add(this.lpConn);
      this.lpConn = data.conn;
      this.lpSeq = 0;
    }
    this.lpMemoryStatus = data.memory_status || null;
    this.lpIsFirst = !!data.is_first;
    this.lpLearner = data.learner || null;
    this.lpRender();
  }

  private onLessonUiUpdate(data: any) {
    if (!data || typeof data !== 'object' || this.lpEnded) return;
    if (!this.lpLessonId || data.lesson_id !== this.lpLessonId) { console.warn('[LessonUI] 別レッスンの通知を破棄'); return; }
    if (typeof data.conn !== 'string' || this.lpOldConns.has(data.conn)) { console.warn('[LessonUI] 以前の接続の通知を破棄'); return; }
    if (data.conn !== this.lpConn) { this.lpConn = data.conn; this.lpSeq = 0; }
    const seq = Number(data.seq);
    if (!Number.isFinite(seq) || seq <= this.lpSeq) { console.warn('[LessonUI] 重複・順序逆転の通知を破棄'); return; }
    this.lpSeq = seq;
    if (!LessonController.LP_PHASES.includes(data.phase)) return;
    if (data.phase !== this.lpPhase) {
      this.lpPhase = data.phase;
      this.lpTextShown = false;             // 段階が変わったら既定（表示／ぼかし）に戻す
    }
    if (typeof data.display_goal === 'string' && data.display_goal) this.lpLiveGoal = data.display_goal;
    if (Number.isInteger(data.provisional_level) && data.provisional_level >= 1 && data.provisional_level <= 5) {
      this.lpLiveLevel = data.provisional_level;
    }
    if (typeof data.focus_stage_id === 'string' && data.focus_stage_id) this.lpFocus = data.focus_stage_id;
    if (Array.isArray(data.plan_items) && data.plan_items.length) {
      this.lpPlanItems = data.plan_items.filter((x: any) => typeof x === 'string' && x).slice(0, 15);
    }
    console.log('[LessonUI] phase:', this.lpPhase, 'seq:', seq);
    this.lpRender();
  }

  private lpIsBlurPhase(): boolean {
    return !this.lpEnded && !!this.lpPhase && LessonController.LP_BLUR_PHASES.includes(this.lpPhase);
  }

  private lpApplyBlur() {
    const blurPhase = this.lpIsBlurPhase();
    this.els.chatArea.classList.toggle('lp-blurred', blurPhase && !this.lpTextShown);
    if (this.lpVisibilityBar) this.lpVisibilityBar.hidden = !blurPhase;
    if (this.lpTextToggle) {
      this.lpTextToggle.textContent = this.lpTextShown ? this.t('lpBlurText') : this.t('lpShowText');
      this.lpTextToggle.setAttribute('aria-pressed', this.lpTextShown ? 'true' : 'false');
    }
  }

  private el(tag: string, cls = '', text: string | null = null): HTMLElement {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== null) e.textContent = text;
    return e;
  }

  private lpRender() {
    this.lpApplyBlur();
    const root = this.lpEl;
    if (!root) return;
    root.replaceChildren();
    if (!this.lpLessonId && !this.lpMemoryStatus) return;   // 記憶の状況がまだ届いていない

    const phase = this.lpEnded ? 'reflection' : this.lpPhase;
    const row = this.el('div', 'lp-status-row');
    row.appendChild(this.el('span', 'lp-status-dot'));
    row.appendChild(this.el('strong', 'lp-status-title', this.tx(`lpPhase_${phase || 'none'}`)));
    const sub = phase ? this.tx(`lpSub_${phase}`) : '';
    if (sub) row.appendChild(this.el('span', 'lp-status-sub', sub));
    if (this.lpLessonId && !this.lpEnded) {
      const end = this.el('button', 'lp-end-btn', this.t('lpEndBtn')) as HTMLButtonElement;
      end.type = 'button';
      end.addEventListener('click', () => this.lpFinishByUser());
      row.appendChild(end);
    }
    root.appendChild(row);

    const usable = this.lpMemoryStatus === 'loaded' || this.lpMemoryStatus === 'empty';
    if (!usable) {
      if (this.lpMemoryStatus) root.appendChild(this.el('div', 'lp-unmeasured', this.t('lpMemoryUnavailable')));
      return;
    }
    const learner = this.lpLearner || {};
    const goal = this.lpLiveGoal || learner.goal || null;
    const box = this.el('div', 'lp-goal-box');
    const head = this.el('div', 'lp-goal-head');
    const copy = this.el('div', '');
    copy.appendChild(this.el('div', 'lp-tiny', this.t('lpGoalLabel')));
    copy.appendChild(this.el('div', 'lp-goal-title', goal || this.t('lpGoalUnset')));
    head.appendChild(copy);
    const liveLevel = this.lpLiveLevel;
    const savedLevel = Number.isInteger(learner.level) ? learner.level : null;
    if (goal) {
      const pill = liveLevel ? this.t('lpLevel', liveLevel, true)
        : savedLevel ? this.t('lpLevel', savedLevel, false) : this.t('lpBeforeMeasure');
      head.appendChild(this.el('span', 'lp-level-pill', pill));
    }
    box.appendChild(head);

    const progress = learner.progress;
    if (progress && progress.total > 0) {
      const bar = this.el('div', 'lp-progress');
      const track = this.el('div', 'lp-track');
      track.setAttribute('role', 'progressbar');
      track.setAttribute('aria-valuemin', '0');
      track.setAttribute('aria-valuemax', '100');
      track.setAttribute('aria-valuenow', String(progress.percent));
      track.setAttribute('aria-valuetext', this.t('lpAchieved', progress.achieved, progress.total));
      const fill = this.el('i');
      fill.style.width = `${Math.max(0, Math.min(100, progress.percent))}%`;
      track.appendChild(fill);
      bar.appendChild(track);
      bar.appendChild(this.el('div', 'lp-percent', `${progress.percent}%`));
      box.appendChild(bar);
      const detail = this.el('div', 'lp-progress-detail');
      const stages: any[] = learner.stages || [];
      const focus = stages.find((st) => st.stage_id === this.lpFocus);
      detail.appendChild(this.el('span', '', this.t('lpAchieved', progress.achieved, progress.total)
        + (focus ? ` · ${focus.title}` : '')));
      detail.appendChild(this.lpPlanButton());
      box.appendChild(detail);
    } else if (this.lpPlanItems && this.lpPlanItems.length) {
      const detail = this.el('div', 'lp-progress-detail');
      detail.appendChild(this.el('span', '', `${this.t('lpProvisionalPlan', this.lpPlanItems.length)} · ${this.t('lpUndetermined')}`));
      detail.appendChild(this.lpPlanButton());
      box.appendChild(detail);
    } else if (goal) {
      box.appendChild(this.el('div', 'lp-unmeasured',
        (liveLevel || savedLevel) ? this.t('lpUndetermined') : this.t('lpUnmeasured')));
    }
    root.appendChild(box);

    // 初回の進行（目的→目標→測定→結果）。固定のウィザードではなく、講師が知らせた段階を示すだけ
    const step = phase ? LessonController.LP_ONBOARD.indexOf(phase) : -1;
    if (this.lpIsFirst && !this.lpEnded && (step >= 0 || !phase)) {
      const cur = Math.max(0, step);
      const path = this.el('div', 'lp-onboard');
      LessonController.LP_ONBOARD.forEach((_p, i) => {
        path.appendChild(this.el('span', i < cur ? 'done' : i === cur ? 'current' : ''));
      });
      path.appendChild(this.el('em', '', this.t('lpOnboard', cur + 1)));
      root.appendChild(path);
    }
  }

  private lpPlanButton(): HTMLElement {
    const b = this.el('button', 'lp-details-btn', this.t('lpPlanBtn')) as HTMLButtonElement;
    b.type = 'button';
    b.setAttribute('aria-haspopup', 'dialog');
    b.addEventListener('click', () => this.lpOpenPlan(b));
    return b;
  }

  private lpOpenPlan(opener: HTMLElement) {
    const sheet = this.lpPlanSheet, overlay = this.lpPlanOverlay;
    if (!sheet || !overlay) return;
    const learner = this.lpLearner || {};
    sheet.replaceChildren();
    const head = this.el('div', 'lp-plan-head');
    const h = this.el('h3', '', this.t('lpPlanTitle'));
    h.id = 'lpPlanTitle';
    head.appendChild(h);
    const close = this.el('button', 'lp-plan-close', '×') as HTMLButtonElement;
    close.type = 'button';
    close.setAttribute('aria-label', this.t('lpClose'));
    close.addEventListener('click', () => this.lpClosePlan());
    head.appendChild(close);
    sheet.appendChild(head);
    const goal = this.lpLiveGoal || learner.goal;
    if (goal) sheet.appendChild(this.el('div', 'lp-goal-title', goal));
    const list = this.el('ul', 'lp-plan-list');
    const stages: any[] = learner.stages || [];
    if (stages.length) {
      const p = learner.progress;
      if (p) sheet.appendChild(this.el('div', 'lp-tiny', `${p.percent}% · ${this.t('lpAchieved', p.achieved, p.total)}`));
      for (const st of stages) {
        const done = st.status === 'practical' || st.status === 'retained';
        const li = this.el('li', done ? 'done' : st.stage_id === this.lpFocus ? 'focus' : '');
        li.appendChild(this.el('span', '', done ? '✓' : st.status === 'in_progress' ? '●' : '·'));
        li.appendChild(this.el('span', '', st.title));
        li.appendChild(this.el('small', '', this.tx(`lpStatus_${st.status}`)));
        list.appendChild(li);
      }
      sheet.appendChild(list);
      if (learner.next_intent?.text || learner.next_intent?.target_title) {
        sheet.appendChild(this.el('div', 'lp-tiny', this.t('lpNextIntent')));
        sheet.appendChild(this.el('div', 'lp-result-line', learner.next_intent.text || learner.next_intent.target_title));
      }
      sheet.appendChild(this.el('p', 'lp-plan-note', this.t('lpPlanNote')));
    } else if (this.lpPlanItems) {
      for (const title of this.lpPlanItems) {
        const li = this.el('li', '');
        li.appendChild(this.el('span', '', '·'));
        li.appendChild(this.el('span', '', title));
        list.appendChild(li);
      }
      sheet.appendChild(list);
      sheet.appendChild(this.el('p', 'lp-plan-note', this.t('lpProvisionalPlanNote')));
    }
    this.lpPlanOpener = opener;
    overlay.hidden = false;
    close.focus();
  }

  private lpClosePlan() {
    if (!this.lpPlanOverlay || this.lpPlanOverlay.hidden) return;
    this.lpPlanOverlay.hidden = true;
    this.lpPlanOpener?.focus();
  }

  private lpTrapFocus(e: KeyboardEvent) {
    const items = Array.from(this.lpPlanSheet?.querySelectorAll('button') || []) as HTMLElement[];
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  // 「レッスン終了」: 本人の明示的な操作だけで論理レッスンを確定終了する（停止ボタンの一時停止とは別）
  private async lpFinishByUser() {
    if (this.lpEnded || !this.lpLessonId) return;
    if (!window.confirm(this.t('lpEndConfirm'))) return;
    this.lpEnded = true;
    this.container.classList.add('lp-ended');
    this.lpClosePlan();
    this.stopAllActivities();                 // 既存の停止処理（Live を閉じる）。最後の確定発話はサーバーの記録に渡る
    this.lpRender();
    const card = this.lpResultCard();
    card.appendChild(this.el('div', 'lp-result-line', this.t('lpResultChecking')));
    const lessonId = await this.endLesson();
    if (!lessonId) {
      this.lpShowResult(card, { status: 'error' });
      return;
    }
    this.lpPollResult(lessonId, card);
  }

  private lpResultCard(): HTMLElement {
    const card = this.el('div', 'lp-result-card');
    card.setAttribute('role', 'status');
    this.els.chatArea.appendChild(card);
    this.els.chatArea.scrollTop = this.els.chatArea.scrollHeight;
    return card;
  }

  // 終了操作の後だけ、有限時間・バックオフで結果を確認する（起動時・発話ごとには呼ばない）
  private lpPollResult(lessonId: string, card: HTMLElement) {
    this.lpCancelResultPoll();
    const token = ++this.lpPollToken;
    let attempt = 0;
    const tick = async () => {
      if (token !== this.lpPollToken) return;
      let out: any = { status: 'error' };
      try {
        const res = await fetch(`${this.apiBase}/api/lesson/result`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            user_id: this.getUserId(),
            lesson_id: lessonId,
            lesson_key: this.readStorage(localStorage, LessonController.LESSON_KEY_KEY)
          })
        });
        out = res.status === 403 ? { status: 'denied' } : await res.json();
      } catch (e) {
        out = { status: 'error' };
      }
      if (token !== this.lpPollToken) return;           // 画面離脱・新しいレッスンで取り消し済み
      if (out && out.lesson_id && out.lesson_id !== lessonId) return;
      const waiting = ['active', 'finalizing', 'failed', 'error'].includes(out?.status);
      console.log('[LessonResult]', out?.status, 'attempt:', attempt + 1);
      if (waiting && attempt < LessonController.LP_POLL_DELAYS_MS.length) {
        this.lpPollTimer = window.setTimeout(tick, LessonController.LP_POLL_DELAYS_MS[attempt++]);
        return;
      }
      this.lpPollTimer = null;
      this.lpShowResult(card, waiting ? { status: out?.status === 'failed' ? 'failed' : 'timeout' } : out);
    };
    this.lpPollTimer = window.setTimeout(tick, LessonController.LP_POLL_DELAYS_MS[attempt++]);
  }

  private lpCancelResultPoll() {
    this.lpPollToken++;
    if (this.lpPollTimer !== null) { clearTimeout(this.lpPollTimer); this.lpPollTimer = null; }
  }

  private lpShowResult(card: HTMLElement, out: any) {
    card.replaceChildren();
    card.appendChild(this.el('h3', '', this.t('lpResultTitle')));
    const line = (text: string, cls = 'lp-result-line') => card.appendChild(this.el('div', cls, text));
    const st = out?.status;
    if (st === 'completed') {
      const r = out.result;
      if (!r) {
        line(this.t('lpResultSaved'));
      } else {
        if (r.goal) line(`${this.t('lpGoalLabel')}：${r.goal}`);
        if (r.after) {
          const nums = this.el('div', 'lp-result-line');
          nums.appendChild(this.el('span', '', `${r.plan_changed && !r.comparable && !r.baseline ? this.t('lpResultNewPlan') : this.t('lpResultProgress')}　`));
          const big = this.el('span', 'lp-result-nums',
            r.comparable && r.before ? `${r.before.percent}% → ${r.after.percent}%` : `${r.after.percent}%`);
          nums.appendChild(big);
          if (r.comparable && typeof r.delta_points === 'number') {
            nums.appendChild(this.el('span', 'lp-result-delta',
              r.delta_points === 0 ? this.t('lpResultSame') : this.t('lpDelta', r.delta_points)));
          }
          card.appendChild(nums);
          line(this.t('lpAchieved', r.after.achieved, r.after.total));
          if (r.baseline) line(this.t('lpResultBaseline'));
          else if (r.plan_changed && !r.comparable) line(this.t('lpResultPlanChanged'));
          else if (!r.comparable) line(this.t('lpResultNotComparable'));
        } else {
          line(this.t('lpResultNoPlan'));
        }
        if (r.plan_change_reason) line(r.plan_change_reason);
        for (const title of (r.newly_achieved || [])) {
          const l = this.el('div', 'lp-result-line');
          l.appendChild(this.el('span', 'lp-result-new', this.t('lpResultNew')));
          l.appendChild(document.createTextNode(String(title)));
          card.appendChild(l);
        }
        for (const a of (r.achievements || [])) line(String(a));
        if (r.next_intent) line(`${this.t('lpResultNext')}：${r.next_intent}`);
      }
    } else if (st === 'empty') {
      line(this.t('lpResultEmpty'));
    } else if (st === 'retry_exhausted') {
      line(this.t('lpResultExhausted'));
    } else if (st === 'failed') {
      line(this.t('lpResultFailed'));
    } else if (st === 'timeout') {
      line(this.t('lpResultPending'));
    } else if (st === 'denied') {
      line(this.t('lpResultDenied'));
    } else {
      line(this.t('lpResultError'));
    }
    // 新しいレッスンは正規の開始処理で始める（ページを読み込み直す。lesson_id は終了時に消してある）
    const again = this.el('button', 'lp-new-lesson-btn', this.t('lpNewLesson')) as HTMLButtonElement;
    again.type = 'button';
    again.addEventListener('click', () => { this.lpCancelResultPoll(); window.location.reload(); });
    card.appendChild(again);
    this.els.chatArea.scrollTop = this.els.chatArea.scrollHeight;
  }
}
