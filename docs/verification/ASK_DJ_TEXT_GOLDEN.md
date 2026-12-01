# Audio-free Ask DJ release regression

Core packaging runs the EN/NL Golden regression before building the Home
Assistant artifact. The standalone prompt catalogue has a minimum of 100 distinct
requests after normalizing punctuation, case and whitespace. The conversation
chains and additional wording variations run separately from that count.

The regression covers named and ambiguous requests, partial sentences,
misspellings, option selection, changes of subject, and closing a conversation.
It uses fixture providers and no live speaker, microphone, or audio generation
for the text cases. The registered Home Assistant `djconnect.ask_dj` action is
also exercised with `audio_response: never`.

Without a DJ Session, Ask DJ can still answer help and grounded artist questions,
show private playlists with authorized music access, and read the current track
or speaker when the backend reports one. Changing the Session mood, DJ presence
or character requires an active DJ Session. A follow-up without a subject or an
available choice cannot start playback or acquire an unrelated subject.
