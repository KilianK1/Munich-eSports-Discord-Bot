# Matchkalender und Ergebnisse

## Für Captains

- Öffne den Eingabekanal deiner Abteilung und verwende `/match add`. Bei einer passenden Teamrolle erkennt der Bot dein Team automatisch. Wenn du mehreren Teams angehörst, wähle das Team im Feld `mein_team`.
- Mit `/match add-form` kannst du Gegner, Wettbewerb, Datum und Uhrzeit aus Vorschlägen wählen. Öffne danach das vorausgefüllte Formular. Für eigene Angaben kannst du die Auswahl überspringen oder Werte im Formular ändern. Wähle bei mehreren passenden Teams zuerst `mein_team` im Befehl aus.
- Gib Gegner, Datum, Uhrzeit und Liga oder Turnier an. Die Felder zeigen Vorschläge. Neue Wettbewerbe und Gegner kannst du direkt eintragen. Stream, Matchseite und Serienformat sind optional. Die Links erscheinen öffentlich im Kalender.
- Beim Datum kannst du direkt `morgen`, `heute` oder `übermorgen` tippen. Bei der Uhrzeit geht `20:30` genauso wie `2030` oder `20.30`.
- Nach `/match add` erscheint ein Matchpost im Eingabekanal mit „Bearbeiten“, „Absagen“ und „Ergebnis eintragen“. Die Buttons funktionieren auch nach einem Discord- oder Bot-Neustart. Eine Absage bestätigst du privat. Ab Spielbeginn kannst du die Punktzahl deines Teams und die des Gegners getrennt eintragen.
- Im Formular kommen die öffentlichen Links in ein gemeinsames Feld. Die erste Zeile ist für den Stream, die zweite für die Matchseite. Mit `-` lässt du einen Link aus oder entfernst ihn.
- Bei einem neuen, kommenden Match wird die Teamrolle direkt in der Karte erwähnt. Änderungen am Match lösen keinen weiteren Ping aus.
- `/match list` zeigt deine offenen Matches und verlinkt direkt zu ihren Matchposts. Mit `status`, `team`, `tage_zurueck` und `limit` kannst du die Liste eingrenzen und auch abgeschlossene oder abgesagte Matches finden.
- Du kannst auch `/match edit`, `/match cancel` und `/match result` verwenden. Mit `-` entfernst du einen optionalen Link oder das Format. Beim Slash-Befehl behalten ausgelassene Felder ihren Wert.

Der Matchpost und die Wochenkarte zeigen „🔴 LIVE“ ab der eingetragenen Startzeit für bis zu zwei Stunden. Sobald ein Ergebnis eingetragen oder das Match abgesagt wird, verschwindet der Hinweis. Die Vorschau unter den Wochenposts zeigt laufende Matches und Starts der nächsten 24 Stunden in separaten Karten. Bei laufenden Matches steht „🔴 LIVE“ direkt über der Paarung.

## Für die Matchverwaltung

- Mit `/match admin-edit` kannst du Details und Punktzahlen berichtigen. Für eine falsche Teamzuordnung wählst du ein anderes registriertes Team desselben Spiels und dessen Captain. Mit `/match transfer` übergibst du ein Match an einen Captain desselben Teams. `/match admin-delete` blendet einen Fehleintrag nach Bestätigung aus.
- Wenn eine nachgetragene Woche die Reihenfolge ändert, sortiert der Bot die Wochenposts automatisch. Betroffene Wochen erscheinen als neue Nachrichten und bekommen neue Links.
- Mit `/match-calendar refresh` reparierst du eine Woche. Mit `/match-calendar rebuild` und `bestaetigen: Ja` setzt du die Wochenposts chronologisch neu. Ihre Nachrichtenlinks können sich ändern.
- Der Bot bestätigt das Speichern direkt. Kalender und Eingabekanal werden danach aktualisiert. Wenn der Kalender länger veraltet bleibt, prüfe die Kanalrechte und das Bot-Protokoll.

## Einrichtung

- In `.env` legt `RESULTS_CHANNEL_ID` den öffentlichen Kalenderkanal fest. `RESULTS_INPUT_CHANNELS` ordnet die Eingabekanäle den Abteilungskürzeln in `TEAM_DEPARTMENTS` zu. Eingabe- und Kalenderkanäle sind separate Vereinskanäle.
- `RESULTS_CAPTAIN_ROLE_ID` ist die gemeinsame Captain-Rolle. `RESULTS_MANAGER_ROLE_IDS` enthält die Match-Verwaltungsrollen als kommagetrennte IDs. Jede eingetragene Rolle verwaltet alle Spiele und kann den Kalender reparieren. Änderungen an den Emotes in `RESULTS_GAME_ICONS` gelten nach dem Bot-Neustart auch für bestehende Matches.
- Gib dem Bot in den verwendeten Kanälen Rechte zum Anzeigen, Senden und Lesen des Nachrichtenverlaufs und zum Einbetten von Links. Für den Teamping muss die Teamrolle erwähnbar sein oder der Bot im Eingabekanal Rollen erwähnen dürfen. Kontrolliere, dass die Teams ihren Eingabekanal sehen können.
- Der Vereinsbot speichert Teamregister und Matches in `data/club.sqlite`. Beim ersten Öffnen übernimmt er das bisherige `data/teams.json`. Spiele, Testergebnisse und Auditdaten gehören zu der konfigurierten Guild. Das `data`-Verzeichnis muss bei einem Bot-Update erhalten bleiben.
- Für den Testserver eine separate App mit eigener `.env` und `RESULTS_TEST_GUILD_ID` starten. `python main.py --results-only` lädt dort die Kalenderbefehle und verwendet `data/club_test.sqlite`. Ein vorhandenes `data/teams_test.json` kann die Testteams mit Rollen- und Kanal-IDs für die erste Einrichtung liefern.
