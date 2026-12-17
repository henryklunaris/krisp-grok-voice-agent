# Can a second voice hijack your booking?

Call a simulated hair salon and listen to the same caller audio before and after Krisp Voice Isolation. Hear what the microphone picked up and what reached the agent. The receptionist has no calendar access.

**Start here for the video tutorial** — [One-agent setup with Claude Code, Codex or another assistant](SETUP.md). Set `SHOW_RAW=0` in Render before your first call to follow the example and keep both caller recordings. The unchanged Blueprint defaults to comparison mode.

**Krisp sign-up link** — see the video description.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/henryklunaris/krisp-grok-voice-agent)

![Call studio with Krisp OFF and ON side by side](docs/studio.png)

## How the tutorial works

The caller dials Twilio. Your Render service streams the caller audio to Krisp and sends the isolated speech to Grok. Grok replies through Render and Twilio. You can compare the saved caller audio before and after isolation.

<details>
<summary>Optional comparison mode and its extra usage</summary>


```text
                         ┌─ Original audio ───▶ Grok A ─┐
Phone → Twilio → Server ─┤                              ├─ Selected reply → Twilio → Phone
                         └─ Krisp isolation ──▶ Grok B ─┘
```

One phone call feeds two independent sessions. Both receive the same performance, with isolation applied to one copy. Only the selected session speaks back to the caller. The other session can diverge because the caller never hears it. A change in an AI reply alone doesn't establish the effect of filtering. Compare the **Caller** tracks first.

</details>

**Before testing** get everyone's permission, including people speaking in the background. Calls are recorded automatically. The server saves audio, transcripts, timings and ZIPs in `recordings/`. Anyone with the dashboard password can access them. Use test details and a dedicated number. Twilio handles phone calls, Krisp receives audio for isolation and xAI receives each enabled branch. The default comparison sends unfiltered audio to xAI too. Provider usage can incur charges, including two Grok sessions. Anyone who dials your number can generate costs. Disconnect the webhook after testing.

## 1. Set up the voice agent

In the [xAI console](https://console.x.ai/), create a voice agent. Copy [the salon instructions](prompt.txt) into its prompt, choose a voice and save. Copy its agent ID and generate an API key. If you configure a separate greeting, use the opening question in the prompt.

Use the Krisp sign-up link in the video description to create a developer account and generate an API key. You'll also need a voice-capable number and its account's auth token from [Twilio](https://console.twilio.com/).

## 2. Deploy the server

Use **Deploy to Render** above, or fork the repository and select **New → Blueprint** in [Render](https://dashboard.render.com/). Select the fork and review [render.yaml](render.yaml). Supply these values in Render. Keep them off camera and out of Git.

| Variable | What to enter |
| --- | --- |
| `KRISP_API_KEY` | Krisp developer API key |
| `XAI_API_KEY` | xAI API key for the agent's team |
| `XAI_AGENT_ID` | The saved voice agent's ID |
| `TWILIO_AUTH_TOKEN` | Auth token from the account that owns the number |
| `DASHBOARD_PASSWORD` | A long, unique password you generate |

Deploy one instance. Open its HTTPS address, enter any username and your dashboard password, and wait for **Connected**. Test **Start browser call** with headphones first. Allow microphone access. A browser call skips Twilio.

The template selects the free plan and disables automatic redeploys. A sleeping instance can miss the start of a call. Open the dashboard before dialling or select an always-on instance. Storage is temporary by default. To keep future calls across redeploys, attach a persistent disk at `/opt/render/project/src/recordings` on a compatible plan before recording. Export any existing calls first. Files accumulate until you remove them.

## 3. Connect Twilio

Open **Phone Numbers → Manage → Active numbers**, select your test number, and find **A call comes in** in its voice configuration. Save these settings, replacing the host with the address from your own deployment.

| Setting | Value |
| --- | --- |
| Handler | Webhook |
| URL | `https://YOUR-SERVICE.onrender.com/voice` |
| HTTP method | GET |

This changes where inbound calls go. Save the previous settings if you plan to restore them. Point Twilio directly at this server. The server opens Grok via the agent ID. No separate phone-number import in Grok or Twilio Account SID field is needed here.

Twilio requests [call instructions](https://www.twilio.com/docs/usage/webhooks/voice-webhooks) at `/voice`. The server validates the signature and returns [bidirectional streaming instructions](https://www.twilio.com/docs/voice/twiml/stream) for `/twilio`. Render supplies the public address automatically.

## 4. Run the test

1. Use one call at a time. Leave **Live agent** on **Krisp ON** for your first call. That setting affects everyone connected to this server.
2. Ask for Wednesday at 9. Have someone nearby say “Friday instead.” Listen to the time and day the agent reads back.
3. Hang up. Open **Call history**, select the call and choose **Caller**. Click a waveform to seek. Switch between **Krisp OFF** and **Krisp ON** at the same instant.
4. Choose **Full call** to include generated replies. These mixes can include interrupted replies that never played on the phone. Use **Save full call WAV** or download the ZIP for the original tracks. **Focus view** hides controls for filming.

### A separate call with Krisp completely bypassed

Click **Bypass Krisp next phone call**, wait for confirmation and dial. The next inbound call uses only one raw Grok session. Even a failed setup consumes the switch. A restart clears it. A browser call doesn't use it. Repeat normally for the second take. Label those takes as separate calls.

![The one-call bypass armed before dialing](docs/bypass.png)

Choosing **Krisp OFF** in the live selector still runs both branches in comparison mode. Set `SHOW_RAW=0` to normally use only the isolated Grok session. The app still records original caller audio.

## Local development

Use Python 3.13 and a fresh directory. On macOS or Linux run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -v
cp -n .env.example .env
```

Fill in the two API keys and dashboard password in `.env`. Leave the agent ID blank to try the local prompt. Run `python server.py` and open [localhost](http://localhost:8765). Tests use simulated services and temporary files. For local phone calls, set `PUBLIC_URL` to the HTTPS origin of your tunnel and supply the Twilio token. Restart after changing environment variables.

## Check a failed call

- **No answer** — check that the service is awake and `/health` returns `ok`. This checks the web process only.
- **403 from /voice** — use the exact public URL, GET, no trailing slash or query string, and the correct account's auth token.
- **Dashboard reconnecting** — reload and sign in after restarts. Use the Render service URL or set `PUBLIC_URL` to your custom HTTPS origin without a path.
- **Missing reply** — check provider credits, agent ID and API access. The round-trip indicator measures server-to-Krisp frame timing, only one component of call latency.

This is a single-user demonstration. Review access, retention, call limits and costs before any wider use. See [Krisp developer docs](https://developers-docs.krisp.ai/docs/getting-started) and [Render Blueprints](https://render.com/docs/infrastructure-as-code).

## License

The code is available under the [MIT License](LICENSE). The Krisp logo and third-party trademarks remain the property of their respective owners.
