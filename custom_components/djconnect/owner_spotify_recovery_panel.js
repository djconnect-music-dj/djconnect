/* Home Assistant-native admin panel; no credential or direct Spotify token I/O. */
class DjconnectOwnerSpotifyRecovery extends HTMLElement {
  set hass(hass) {
    this._hass = hass;
    if (!this.shadowRoot) {
      this.attachShadow({mode: "open"});
      const shell = document.createElement("section");
      this.status = document.createElement("p");
      this.status.textContent = "Herstel uitsluitend de Spotify-verbinding van het bestaande DEFAULT-profiel.";
      shell.append(this.status);
      this.start = this.button("Start Spotify-herstel", () => this.begin());
      this.spotify = document.createElement("a");
      this.spotify.textContent = "Open Spotify en geef opnieuw toestemming";
      this.spotify.target = "_blank";
      this.spotify.rel = "noopener noreferrer";
      this.spotify.hidden = true;
      this.inspect = this.button("Controleer Spotify-account", () => this.check());
      this.confirm = this.button("Bevestig dit Spotify-account", () => this.commit());
      this.inspect.hidden = true;
      this.confirm.hidden = true;
      shell.append(this.start, this.spotify, this.inspect, this.confirm);
      this.shadowRoot.append(shell);
    }
  }

  button(label, action) {
    const button = document.createElement("button");
    button.textContent = label;
    button.addEventListener("click", async () => {
      button.disabled = true;
      try { await action(); }
      catch { this.status.textContent = "Herstel is niet bevestigd. Open deze pagina opnieuw als de verbinding is verlopen."; }
      finally { button.disabled = false; }
    });
    return button;
  }

  call(action, extra={}) {
    return this._hass.connection.sendMessagePromise({
      type: "djconnect/owner_spotify_recovery/" + action,
      ...extra,
    });
  }

  async begin() {
    const entry = await this.call("candidate");
    const result = await this.call("start", {profile: entry.profile, consent: true});
    const url = new URL(result.authorize_url);
    if (url.origin !== "https://accounts.spotify.com" || url.pathname !== "/authorize") {
      throw new Error("Unexpected OAuth origin");
    }
    this.receipt = result.receipt;
    this.spotify.href = url.href;
    this.spotify.hidden = false;
    this.inspect.hidden = false;
    this.status.textContent = "Open Spotify in een apart tabblad. Kom daarna terug naar ditzelfde Home Assistant-tabblad.";
  }

  async check() {
    const result = await this.call("inspect", {receipt: this.receipt});
    if (result.status !== "confirmation_required") {
      this.status.textContent = "Spotify-aanmelding is nog niet geverifieerd.";
      return;
    }
    this.account = result.spotify_account;
    this.confirm.hidden = false;
    const previous = result.previous_account_independently_verified
      ? " Dit komt overeen met het eerder vastgelegde account."
      : " Er is geen oude account-ID om automatisch mee te vergelijken.";
    this.status.textContent = "Spotify bevestigt: " + (result.spotify_display_name || "") +
      " (account-ID: " + this.account + ")." + previous +
      " Bevestig alleen als dit het bedoelde account voor DEFAULT is.";
  }

  async commit() {
    const result = await this.call("confirm", {receipt: this.receipt, account: this.account, approve: true});
    if (result.status !== "provider_owner_recovered") throw new Error("No durable confirmation");
    this.status.textContent = "De Spotify-verbinding voor DEFAULT is hersteld en gecontroleerd.";
    this.start.hidden = this.spotify.hidden = this.inspect.hidden = this.confirm.hidden = true;
    this.receipt = this.account = undefined;
  }
}
customElements.define("djconnect-owner-spotify-recovery", DjconnectOwnerSpotifyRecovery);
