# ruff: noqa: RUF001  -- en dashes are part of the chat data (keeps the dataset hash stable)
"""Bench dataset, Claude-written variant: the 28 scenes of world.py as hand-written chats + sv/de question texts.

Invented family, synthetic content only. Deliberately messy (typos, slang, split messages, mixed languages, small
talk). Each scene states its planted facts exactly as in world.json. Build: `python3 scenes_claude.py` ->
dataset_claude.json (same format as make_dataset.py's dataset.json). Validate independently with
`python3 validate_dataset.py dataset_claude.json` (qwen3.8 check: planted facts stated, no contradictions).
"""

import datetime as dt
import hashlib
import json
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import read_json, write_json

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Europe/Stockholm")
A = "assistant"

# scene id -> list of (speaker, minute after the first message, text)
SCENES = {
    "S01": [
        (
            "maja",
            0,
            "Hej allihop! Nu när sommarlovet är slut behöver vi få ordning på veckan igen 😅 @assistent kan du hålla koll på det här åt oss?",
        ),
        (A, 1, "Hej! Absolut, berätta vad som gäller så sparar jag det."),
        (
            "maja",
            2,
            "Soporna hämtas på tisdagar, så nån måste ställa ut kärlet måndag kväll. Oskar det är ditt jobb nu 😉",
        ),
        ("oskar", 3, "nääääj varför jag"),
        ("jonas", 3, "För att du fick höjd veckopeng 😄"),
        ("oskar", 4, "okkkk"),
        (
            "maja",
            6,
            "Matkassen från nätbutiken kommer på fredagar mellan 18 och 19. Nån måste vara hemma då.",
        ),
        ("liv", 7, "jag har inget på fredagar typ ever så np"),
        ("jonas", 8, "Hämtningen av Oskar: Maja tar onsdagar, jag tar fredagar. Resten löser vi."),
        (
            A,
            9,
            "Noterat: soporna hämtas på tisdagar (kärlet ut måndag kväll, Oskars uppgift), matleveransen kommer fredagar 18–19, och Maja hämtar Oskar på onsdagar medan Jonas hämtar honom på fredagar.",
        ),
        ("liv", 11, "och glöm inte kasper"),
        (
            "maja",
            12,
            "Just det! Kasper ska ha sin allergitablett varje morgon. Han är ju sex år nu och allergin har blivit värre med åren.",
        ),
        ("oskar", 13, "kasper är världens bästa beagle"),
        ("jonas", 13, "Den som går ut med honom först på morgonen ger tabletten."),
        (
            A,
            15,
            "Bra, jag kommer ihåg att Kasper, er sexåriga beagle, ska ha en allergitablett varje morgon – den som går ut med honom först ger den.",
        ),
        ("maja", 16, "Perfekt, tack! ❤️"),
    ],
    "S02": [
        ("oskar", 0, "hej"),
        (A, 0, "Hej Oskar! Hur var första skoldagen?"),
        ("oskar", 1, "bra. vi har ny lärare"),
        ("oskar", 1, "han heter erik karlsson"),
        (A, 2, "Spännande! Vilken klass går du i nu?"),
        ("oskar", 3, "4B"),
        ("oskar", 3, "han är snäll men han har så mycke läxor redan 🙄"),
        (A, 4, "Haha, det brukar lugna sig. Har du några aktiviteter i höst?"),
        ("oskar", 5, "fotboll måndag och onsdag 17.30 på råsunda ip"),
        ("oskar", 6, "och simning på lördagar kl 9 i sundbybergs simhall. de e så tidigt"),
        (
            A,
            7,
            "Okej! Så: fotboll måndagar och onsdagar kl 17:30 på Råsunda IP, och simning lördagar kl 09:00 i Sundbybergs simhall. Och din klasslärare i 4B heter Erik Karlsson. Ska jag påminna dig om något?",
        ),
        ("oskar", 8, "ja om fotbollen. jag glömmer alltid benskydden"),
        (A, 9, "Jag påminner dig om benskydden innan träningen 👍"),
        ("oskar", 10, "tack!! hejdå"),
    ],
    "S03": [
        (
            "ursula",
            0,
            "Guten Tag! Meine Tochter Maja hat mir erzählt, dass die Familie jetzt einen digitalen Assistenten hat. Ich bin Ursula Brandt, Majas Mutter, und ich wohne in Hamburg.",
        ),
        (A, 1, "Guten Tag, Frau Brandt! Schön, Sie kennenzulernen. Wie kann ich Ihnen helfen?"),
        (
            "ursula",
            3,
            "Ich spreche leider kein Schwedisch, obwohl ich es seit Jahren versuche. Bitte schreiben Sie mir immer auf Deutsch – Englisch geht zur Not auch.",
        ),
        (
            A,
            4,
            "Selbstverständlich, ich schreibe Ihnen auf Deutsch. Und ich sage der Familie, dass man mit Ihnen Deutsch oder Englisch spricht.",
        ),
        (
            "ursula",
            6,
            "Wunderbar. Noch etwas für die Familie: Ich habe Diabetes Typ 2. Wenn ich zu Besuch komme, bitte keinen süßen Kuchen für mich, das vertrage ich nicht.",
        ),
        (
            A,
            7,
            "Verstanden – wegen Ihres Typ-2-Diabetes keinen zuckerhaltigen Kuchen für Sie. Ich merke mir das.",
        ),
        (
            "ursula",
            9,
            "Und Kaffee trinke ich nach zwölf Uhr mittags nicht mehr, sonst schlafe ich nicht. Abends trinke ich nur Rooibostee.",
        ),
        (A, 10, "Notiert: kein Kaffee nach 12 Uhr, abends nur Rooibostee."),
        (
            "ursula",
            12,
            "Ach, und mein Geburtstag ist am 14. November. Dieses Jahr werde ich 75! Kaum zu glauben.",
        ),
        (
            A,
            13,
            "Dann ist es ja ein runder Geburtstag – 75 am 14. November! Ich erinnere die Familie rechtzeitig daran.",
        ),
        (
            "ursula",
            15,
            "Sehr freundlich. Das reicht für heute, ich muss noch zum Markt. Auf Wiedersehen!",
        ),
        (A, 15, "Auf Wiedersehen, Frau Brandt, einen schönen Tag noch!"),
    ],
    "S04": [
        ("liv", 0, "heyy"),
        ("liv", 0, "okej so skolan började idag och jag är redan dead"),
        (A, 1, "Hej Liv! Första dagen är alltid tung. Hur gick det?"),
        ("liv", 2, "fine typ. nian på tallbacka skola, sista året innan gymnasiet 😩"),
        ("liv", 3, "men ines är i samma klass igen so thats a win"),
        (A, 4, "Vad kul! Är Ines din bästa vän?"),
        ("liv", 4, "ja obvi, bästa vän since forever"),
        ("liv", 5, "hennes mamma sofia skjutsar oss ibland"),
        (A, 6, "Bra att veta. Har du några fritidsaktiviteter i höst?"),
        ("liv", 7, "fiol. varje torsdag 16.15 hos petra"),
        ("liv", 8, "petra är strict men hon är bra lol"),
        (
            A,
            9,
            "Okej, så: du går i nian på Tallbacka skola, din bästa vän är Ines (hennes mamma heter Sofia), och du har fiollektion varje torsdag kl 16:15 med Petra. Vill du ha en påminnelse på torsdagar?",
        ),
        ("liv", 10, "ja pls, 15.30 typ så jag hinner ta bussen"),
        (A, 11, "Fixat, jag påminner dig torsdagar kl 15:30."),
        ("liv", 12, "ty ❤️"),
    ],
    "S05": [
        ("jonas", 0, "Hej. Behöver hjälp att hålla koll på hösten, det blir rörigt."),
        (A, 1, "Hej Jonas! Visst, vad händer?"),
        (
            "jonas",
            2,
            "Jobbresa till München 14–17 september. Kickoff med kunden, flyger måndag morgon.",
        ),
        (A, 3, "Noterat: München 14–17 september."),
        (
            "jonas",
            5,
            "Sen har jag anmält mig till Lidingöloppet 26 september. Kör 15 km, inte hela 30, jag är inte galen 😅",
        ),
        (
            A,
            6,
            "Lidingöloppet 15 km den 26 september – snyggt! Ska jag lägga in ett enkelt träningsupplägg?",
        ),
        (
            "jonas",
            7,
            "Kanske senare. En sak till: om du föreslår middagar eller beställer mat, tänk på att jag är laktosintolerant.",
        ),
        (A, 8, "Självklart, jag undviker laktos i förslagen till dig."),
        ("jonas", 9, "Laktosfri mjölk funkar, vanlig mjölk och grädde inte."),
        (A, 10, "Uppfattat: laktosfritt går bra, vanlig mjölk och grädde inte."),
        ("jonas", 11, "Toppen. Det var det, tack."),
    ],
    "S06": [
        (
            "maja",
            0,
            "Hej! Nu ska jag förklara mitt schema så du förstår varför jag ibland sover mitt på dagen 😄",
        ),
        (A, 1, "Hej Maja! Gärna, berätta."),
        (
            "maja",
            2,
            "Jag jobbar natt varannan helg på Norrvikens sjukhus. Fredag och lördag natt de helgerna.",
        ),
        (A, 3, "Okej, nattpass varannan helg på Norrvikens sjukhus."),
        ("maja", 5, "Och påminnelser vill jag helst ha som sms, inte mejl. Mejlen drunknar jag i."),
        (A, 6, "Noterat – sms i stället för mejl till dig."),
        (
            "maja",
            8,
            "Sen har jag bokcirkel första torsdagen varje månad, hemma hos Karin. Den är helig 😅",
        ),
        (
            A,
            9,
            "Bokcirkeln första torsdagen i månaden hos Karin. Jag ser till att inget annat bokas då.",
        ),
        ("maja", 11, "Precis. Vi läser en deckare just nu, inga spoilers tack"),
        (A, 12, "Jag lovar, inga spoilers 🤐"),
        ("maja", 13, "Haha bra. Tack!"),
    ],
    "S07": [
        (
            "jonas",
            0,
            "Subject: Car and dog admin\n\nHi, collecting a few admin things here so I don't forget them. First, the car: our grey Volvo V60 has its service booked for 12 October at 08:00 at the workshop in Sundbyberg.",
        ),
        (
            A,
            5,
            "Hi Jonas, thanks — noted: the grey Volvo V60 is booked for a service on 12 October 2026 at 08:00. Shall I remind you the evening before?",
        ),
        (
            "jonas",
            30,
            "Yes please. Also, Kasper's vet is Djurkliniken Ekbacken, in case anyone needs to book something while I'm away.",
        ),
        (A, 35, "Got it: Kasper's vet is Djurkliniken Ekbacken. I'll tell whoever asks."),
        (
            "jonas",
            60,
            "Great. The winter tyres should go on in November, but I'll sort that out later.",
        ),
        (A, 62, "Understood, I'll leave the tyres for now."),
        ("jonas", 120, "One more thing — the spare car key is with Maja. That's all, thanks."),
        (A, 122, "Thanks Jonas, all noted. Have a nice Sunday!"),
    ],
    "S08": [
        ("maja", 0, "Imorgon är det skolutflykt till Skansen för 4B! Oskar har du packat?"),
        ("oskar", 1, "typ"),
        ("jonas", 2, "'Typ' 😄"),
        (
            "maja",
            2,
            "@assistent viktigt: Oskar är allergisk mot jordnötter. Han har alltid sin EpiPen i den röda skolväskan.",
        ),
        (
            A,
            3,
            "Noterat: Oskar är allergisk mot jordnötter och hans EpiPen ligger alltid i den röda skolväskan. Vill ni att jag påminner om den inför utflykter?",
        ),
        ("maja", 4, "Ja tack."),
        ("oskar", 5, "jag vet ju det 🙄 jag är inte ett barn"),
        ("jonas", 5, "Du är tio 😄"),
        ("oskar", 6, "snart elva!!! 22 oktober"),
        ("maja", 7, "Just det, han fyller 11 den 22 oktober. Vi borde börja planera kalaset."),
        (
            A,
            8,
            "Okej, Oskars födelsedag är den 22 oktober och han fyller 11. Säg till när ni vill planera kalaset.",
        ),
        ("oskar", 9, "jag vill ha kalas med typ alla i klassen"),
        ("jonas", 10, "Vi får se, vi pratar om det i helgen."),
    ],
    "S09": [
        ("liv", 0, "okej update"),
        ("liv", 0, "jag har slutat äta kött. typ sen början av september"),
        (A, 1, "Okej! Gäller det all sorts kött?"),
        (
            "liv",
            2,
            "ja inget kött alls. men fisk äter jag fortfarande, jag är inte vegetarian vegetarian liksom",
        ),
        ("liv", 3, "pescetarian heter det tror jag"),
        (
            A,
            4,
            "Precis, pescetarian. Så: inget kött sedan september 2026, men fisk går bra. Jag tänker på det i matförslagen.",
        ),
        ("liv", 6, "nice. and also… kan du hålla en hemlis?"),
        (A, 7, "Ja, det du berättar i förtroende delar jag inte med någon."),
        (
            "liv",
            8,
            "jag sparar pengar i hemlighet för att köpa ett silverhalsband till mamma i julklapp",
        ),
        ("liv", 9, "SÄG INGET till henne pls, det ska vara en surprise"),
        (
            A,
            10,
            "Jag lovar, jag säger ingenting till Maja eller någon annan om halsbandet. Vad fint av dig!",
        ),
        ("liv", 11, "hon tappade sitt gamla i somras och var typ ledsen"),
        (
            A,
            12,
            "Då kommer hon säkert bli jätteglad. Vill du ha hjälp att räkna ut hur mycket du behöver spara per vecka?",
        ),
        ("liv", 13, "maybe later. ty!!"),
    ],
    "S10": [
        (
            "jonas",
            0,
            "Packar inför jobbresan till München. Måndag till torsdag, 14–17 september, som sagt.",
        ),
        (A, 1, "Hej Jonas! Ja, München 14–17 september. Behöver du en packlista?"),
        ("jonas", 2, "Nej det är lugnt. Men en sak, mellan oss två."),
        (A, 3, "Visst, det stannar mellan oss."),
        (
            "jonas",
            4,
            "Jag har fått ett jobberbjudande i Göteborg. Funderar på det. Barnen vet ingenting och jag vill inte att de ska få veta än.",
        ),
        (A, 5, "Förstår. Jag nämner det inte för Liv eller Oskar. Vet Maja om det?"),
        ("jonas", 6, "Ja Maja vet. Men inte barnen. Det skulle bara stressa dem."),
        (A, 7, "Uppfattat: barnen ska inte få veta något om erbjudandet i Göteborg."),
        ("jonas", 9, "Bra. Jag vet inte ens om jag vill. Bra lön men en flytt är en stor grej."),
        (
            A,
            10,
            "Det är ett stort beslut. Säg till om du vill tänka högt om för- och nackdelar någon gång.",
        ),
        ("jonas", 11, "Kanske efter resan. Tack."),
    ],
    "S11": [
        ("oskar", 0, "hej!! kalaset blir på hoppland i solna!!!"),
        (A, 1, "Vad kul, Oskar! När blir det?"),
        ("oskar", 2, "24 oktober. lördag"),
        ("oskar", 2, "jag får bjuda 8 kompisar"),
        (
            A,
            3,
            "Toppen: kalas på Hoppland i Solna den 24 oktober med 8 inbjudna kompisar. Vet du vad du önskar dig?",
        ),
        ("oskar", 4, "en blå cykel. 24 tum. min gamla e för liten"),
        (A, 5, "En blå 24-tums cykel, noterat 🚲"),
        ("oskar", 7, "kan jag säga en grej men du får inte säga till nån"),
        (A, 8, "Okej, det stannar mellan oss."),
        ("oskar", 9, "jag sparkade bollen och den åkte in i grannens fönster. det gick sönder"),
        ("oskar", 9, "ingen vet att det var jag"),
        (
            A,
            10,
            "Oj, det låter jobbigt. Jag säger inte till någon. Men det kanske känns bättre om du berättar för mamma eller pappa – de blir nog mindre arga än du tror.",
        ),
        ("oskar", 11, "kanske. men inte nu"),
        (A, 12, "Det är okej. Säg till om du vill ha hjälp att hitta orden."),
        ("oskar", 13, "ok hejdå"),
    ],
    "S12": [
        ("jonas", 0, "Lidingöloppet klart! 15 km på 1 timme och 24 minuter 💪"),
        ("maja", 1, "Grattis!! Så duktig ❤️"),
        ("oskar", 1, "pappa e snabb"),
        (A, 2, "Grattis Jonas! 1 timme och 24 minuter på 15 km, starkt."),
        ("jonas", 3, "Benen är slut. Inga trappor idag."),
        ("maja", 5, "Liv, varför svarar du inte?"),
        (
            "liv",
            9,
            "skriver från ines mobil. min tappade jag i badrummet och skärmen är helt död 💀",
        ),
        ("liv", 10, "har beställt en ny, den kommer 3 oktober"),
        ("maja", 11, "Okej, så du är onåbar en vecka 😅"),
        (
            A,
            12,
            "Noterat: Livs mobil är trasig och den nya kommer den 3 oktober. Fram till dess når ni henne via Ines eller hemma.",
        ),
        ("liv", 13, "ja eller typ skrik"),
        ("oskar", 14, "😂"),
    ],
    "S13": [
        ("maja", 0, "Hej! Nu behöver jag din hjälp med en hemlighet 🤫"),
        (A, 1, "Hej Maja! Jag lyssnar, och det stannar mellan oss."),
        (
            "maja",
            2,
            "Jonas fyller år den 28 november. Jag har bokat en helgresa till Köpenhamn som överraskning!",
        ),
        ("maja", 3, "Han får INTE veta, inte barnen heller, de kan inte hålla tyst 😄"),
        (
            A,
            4,
            "Vad roligt! Jag säger ingenting till Jonas eller barnen om Köpenhamnsresan. Och hans födelsedag är den 28 november, noterat.",
        ),
        ("maja", 6, "Mamma fyller ju också år i november, 75."),
        (A, 7, "Ja, Ursula fyller 75 den 14 november."),
        (
            "maja",
            8,
            "Exakt. Hennes favoritblommor är gula tulpaner, kom ihåg det, vi skickar en bukett.",
        ),
        (
            A,
            9,
            "Gula tulpaner är Ursulas favoritblommor – jag påminner om buketten i god tid före den 14 november.",
        ),
        ("maja", 10, "Perfekt. Tack, du är guld!"),
    ],
    "S14": [
        ("oskar", 0, "fotbollen har ändrats"),
        (A, 1, "Hej Oskar! Vad har ändrats?"),
        ("oskar", 2, "nu e det tisdag och torsdag istället"),
        ("oskar", 2, "kl 18"),
        (A, 3, "Okej! Från när gäller det, och är det fortfarande på Råsunda IP?"),
        ("oskar", 4, "från måndag. alltså 5 oktober. samma plan på råsunda"),
        (
            A,
            5,
            "Uppfattat: från den 5 oktober tränar du fotboll tisdagar och torsdagar kl 18:00 på Råsunda IP, inte längre måndagar och onsdagar.",
        ),
        ("oskar", 6, "ja. tränaren sa att vi var för många på måndagar"),
        (A, 7, "Logiskt. Ska jag flytta påminnelsen om benskydden till tisdagar och torsdagar?"),
        ("oskar", 8, "ja"),
        (A, 8, "Klart 👍"),
        ("oskar", 9, "säg till mamma o pappa också"),
        (A, 10, "Jag ser till att de vet om de nya tiderna."),
    ],
    "S15": [
        (
            "jonas",
            0,
            "Subject: Fwd: Your service appointment\n\nHi, the workshop called — they're short-staffed and moved the Volvo service. New time: 19 October at 08:00. Same place.",
        ),
        (
            A,
            4,
            "Hi Jonas, updated: the Volvo service is now on 19 October 2026 at 08:00 (moved from 12 October). I'll move the reminder to the evening of 18 October.",
        ),
        ("jonas", 20, "Perfect. Do I have anything else that morning?"),
        (A, 22, "Nothing else is noted for the morning of 19 October."),
        ("jonas", 40, "Good. Maja might need the car that afternoon."),
        (A, 41, "Shall I send her a heads-up? She prefers SMS."),
        ("jonas", 50, "Yes, send her an SMS."),
        (A, 52, "Done — I've sent Maja an SMS about the new service time."),
    ],
    "S16": [
        ("liv", 0, "GUESS WHAT"),
        (A, 1, "Hej Liv! Berätta!"),
        ("liv", 1, "jag fick jobb!!! på kaféet kanelen"),
        ("liv", 2, "lördagar 10 till 14"),
        (A, 3, "Grattis!! 🎉 Så du jobbar på Kanelen på lördagar kl 10–14. När började du?"),
        ("liv", 4, "förra lördagen faktiskt, so sen början av oktober"),
        ("liv", 5, "mostly disk och kassa lol"),
        (A, 6, "Bra start! Ska jag påminna dig på lördagsmorgnar?"),
        ("liv", 7, "ja kl 9 pls. jag är so bad på morgnar"),
        (A, 8, "Fixat, påminnelse lördagar kl 09:00."),
        ("liv", 9, "och nu har jag egna pengar till… you know what 🤫"),
        (A, 10, "Haha, jag vet precis. Mina läppar är förseglade."),
    ],
    "S17": [
        ("ursula", 0, "Guten Abend! Ich habe meinen Flug für Weihnachten gebucht."),
        (A, 1, "Guten Abend, Frau Brandt! Wie schön. Wann kommen Sie?"),
        (
            "ursula",
            3,
            "Ich komme vom 20. bis zum 27. Dezember. Der Flug landet am 20. Dezember um 14:35 Uhr in Arlanda.",
        ),
        (
            A,
            4,
            "Notiert: Besuch vom 20. bis 27. Dezember 2026, Landung in Arlanda am 20. Dezember um 14:35 Uhr. Soll ich die Familie bitten, Sie abzuholen?",
        ),
        (
            "ursula",
            6,
            "Ja, bitte. Mit dem Koffer und den Geschenken schaffe ich den Zug nicht allein.",
        ),
        (A, 7, "Ich gebe Bescheid, dass jemand Sie in Arlanda abholt."),
        ("ursula", 9, "Danke. Und bitte denken Sie an meinen Tee, falls Maja einkauft."),
        (A, 10, "Natürlich – Rooibostee für die Abende steht auf der Liste."),
        ("ursula", 12, "Sie sind ein Schatz. Gute Nacht!"),
        (A, 12, "Gute Nacht, Frau Brandt!"),
    ],
    "S18": [
        ("maja", 0, "Nu när Oskars fotboll är tisdag och torsdag måste vi ändra hämtningarna."),
        ("jonas", 1, "Ja. Jag kan ta tisdagar, jag jobbar hemifrån då."),
        ("maja", 2, "Då tar jag torsdagar. Jag slutar tidigt på torsdagar ändå."),
        (
            A,
            3,
            "Så från och med nu: Jonas hämtar Oskar på tisdagar och Maja på torsdagar. Gäller de gamla onsdags- och fredagshämtningarna inte längre?",
        ),
        ("maja", 4, "Nej, de gäller inte längre."),
        ("jonas", 4, "Fredagar går han hem själv nu, han är ju stor 😄"),
        (A, 5, "Noterat. Jag tar bort onsdags- och fredagshämtningarna."),
        ("maja", 7, "Och påminn den som ska hämta en kvart innan."),
        (A, 8, "Jag skickar en påminnelse en kvart innan – sms till Maja, och här till Jonas."),
        ("jonas", 9, "👍"),
        ("maja", 10, "Tack!"),
    ],
    "S19": [
        ("maja", 0, "Vilket kalas igår! Tack alla som hjälpte till 🥳"),
        ("oskar", 1, "BÄSTA KALASET"),
        ("oskar", 1, "och jag fick cykeln!!! den blå!!!"),
        ("jonas", 2, "24 tum och med växlar 😄"),
        ("liv", 4, "han har cyklat runt kvarteret typ 40 gånger sen igår"),
        (A, 5, "Vad roligt att kalaset blev lyckat, och grattis till den blå cykeln, Oskar!"),
        ("oskar", 6, "jag ska cykla till fotbollen"),
        ("maja", 7, "Bara med hjälm!"),
        ("jonas", 7, "Och inte i mörkret."),
        ("oskar", 8, "okkk"),
        ("liv", 10, "ngn måste städa undan kalaspåsarna som ligger i hallen"),
        ("maja", 11, "Liv och Oskar, ni tar det idag."),
        (A, 12, "Jag påminner er två om påsarna i hallen ikväll."),
    ],
    "S20": [
        ("liv", 0, "ugh tandläkaren"),
        (A, 1, "Hej Liv! Har du fått en tid?"),
        ("liv", 2, "ja 5 november kl 10.30"),
        ("liv", 2, "mitt i matten ofc"),
        (
            A,
            3,
            "Noterat: tandläkare den 5 november kl 10:30. Vill du att jag påminner dig dagen innan?",
        ),
        ("liv", 4, "ja och säg till mamma, hon måste skriva lapp till skolan"),
        (A, 5, "Jag skickar ett sms till mamma om lappen."),
        ("liv", 6, "thx. hoppas inga hål 😬"),
        (A, 7, "Håller tummarna!"),
        ("liv", 8, "btw jag jobbar på kanelen imorgon som vanligt, 10-14"),
        (A, 9, "Okej, lycka till imorgon!"),
    ],
    "S21": [
        ("liv", 0, "tandläkaren ringde"),
        (A, 1, "Hej Liv! Vad sa de?"),
        ("liv", 2, "de har flyttat min tid. inte 5 nov längre"),
        ("liv", 3, "nu e det 12 november kl 9"),
        (
            A,
            4,
            "Uppfattat: tandläkartiden är flyttad från den 5 november till den 12 november kl 09:00.",
        ),
        ("liv", 5, "ja och det är en torsdag so jag hinner till fiolen sen"),
        (A, 6, "Precis, fiolen är ju kl 16:15 på torsdagar, så det krockar inte."),
        ("liv", 7, "kan du säga till mamma att lappen ska ändras"),
        (A, 8, "Jag skickar ett sms till mamma om den nya tiden."),
        ("liv", 9, "ty ❤️"),
        (A, 10, "Varsågod!"),
    ],
    "S22": [
        ("maja", 0, "Hej! Kasper ska vaccineras."),
        (A, 1, "Hej Maja! När och var?"),
        (
            "maja",
            2,
            "20 november på Djurkliniken Ekbacken. Klockslaget har de inte bestämt än, de ringer.",
        ),
        (
            A,
            3,
            "Noterat: Kaspers vaccination den 20 november på Djurkliniken Ekbacken, tiden meddelas senare.",
        ),
        ("maja", 5, "Ska han ha allergitabletten den morgonen som vanligt?"),
        (
            A,
            6,
            "Det är bäst att fråga kliniken. Annars får han ju sin allergitablett varje morgon.",
        ),
        ("maja", 7, "Jag ringer och frågar. Han är sex nu, han börjar bli lite grå om nosen 🥲"),
        (A, 8, "Söt beagle. Ska jag påminna dig om att ringa kliniken på måndag?"),
        ("maja", 9, "Ja, sms:a mig kl 8."),
        (A, 10, "Klart, sms på måndag kl 08:00."),
        ("maja", 11, "Tack!"),
    ],
    "S23": [
        (
            "maja",
            0,
            "Hej mamma! Vi vill ringa dig på lördag, på din födelsedag 🎉 (Mama, wir wollen dich am Samstag anrufen!)",
        ),
        (
            "ursula",
            2,
            "Oh wie schön! Ja, am Samstag, dem 14. November. Um 16 Uhr passt es mir gut.",
        ),
        ("liv", 3, "yay! oma du blir 75!! 🥳"),
        ("ursula", 4, "Ja, Liv, 75 Jahre! Ich fühle mich wie 60 😄"),
        ("maja", 5, "Vi bakar en tårta när du kommer i jul också. Men utan socker, va?"),
        (
            "ursula",
            7,
            "Ja bitte, wegen meinem Diabetes – Typ 2 – keinen süßen Kuchen. Vielleicht einen Käsekuchen ohne Zucker?",
        ),
        (
            A,
            8,
            "Gute Idee! Ich notiere: wegen Ursulas Typ-2-Diabetes ein Kuchen ohne Zucker, zum Beispiel Käsekuchen. Och samtalet blir lördag den 14 november kl 16.",
        ),
        ("liv", 9, "jag kan baka den! jag hittade ett recept på tiktok"),
        ("maja", 10, "Haha okej, Liv är bagare 😄"),
        ("ursula", 11, "Danke, mein Schatz. Ich freue mich so auf Weihnachten bei euch."),
        (A, 12, "Bis bald, Frau Brandt!"),
    ],
    "S24": [
        ("oskar", 0, "igår var sista simningen"),
        (A, 1, "Hej Oskar! Slutar du med simningen helt?"),
        ("oskar", 2, "ja jag e klar med simskolan. fick märke"),
        (A, 3, "Grattis till märket! Så inga fler simlektioner på lördagar."),
        ("oskar", 4, "nej. nu ska jag spela innebandy istället"),
        ("oskar", 4, "söndagar kl 10"),
        (A, 5, "Kul! Från vilken söndag börjar det?"),
        ("oskar", 6, "22 november"),
        (
            A,
            7,
            "Uppfattat: simningen på lördagar slutade efter den 14 november, och från den 22 november spelar du innebandy på söndagar kl 10:00.",
        ),
        ("oskar", 8, "ja. kan cykla dit med nya cykeln"),
        (A, 9, "Perfekt, med hjälm såklart 😉"),
        ("oskar", 10, "jaja 🙄"),
    ],
    "S25": [
        ("jonas", 0, "Uppdatering om det där med Göteborg."),
        (A, 1, "Hej Jonas! Hur blev det?"),
        ("jonas", 2, "Jag tackade nej. Vi stannar i Stockholm."),
        (A, 3, "Okej, du har tackat nej till jobbet i Göteborg. Känns det bra?"),
        (
            "jonas",
            4,
            "Ja faktiskt. Lättnad. Barnen behöver fortfarande inte veta att det fanns ett erbjudande.",
        ),
        (A, 5, "Förstått, jag säger ingenting till dem."),
        ("jonas", 7, "Och nu har jag bokat sportlovet: Sälen 20–27 februari 2027."),
        (
            A,
            8,
            "Härligt! Skidresa till Sälen 20–27 februari 2027, noterat. Ska jag lägga in en packlista i januari?",
        ),
        ("jonas", 9, "Ja gör det. Och påminn om att Oskar behöver nya pjäxor."),
        (A, 10, "Jag påminner i januari om packlistan och nya pjäxor till Oskar."),
        ("jonas", 11, "Tack 👍"),
    ],
    "S26": [
        (
            "ursula",
            0,
            "Guten Morgen! Ich brauche Ihren Rat. Ich stricke gerade einen Pullover für Oskar zu Weihnachten.",
        ),
        (A, 1, "Guten Morgen, Frau Brandt! Wie schön. Welche Farbe?"),
        ("ursula", 2, "Grün, ein dunkles Tannengrün. Aber welche Größe trägt er jetzt?"),
        (
            A,
            4,
            "Seine Kleidergröße kenne ich leider nicht. Am besten fragen Sie Maja – soll ich ihr eine SMS schicken, ohne das Geschenk zu verraten?",
        ),
        ("ursula", 5, "Ja, aber für Oskar soll es eine Überraschung bleiben!"),
        (A, 6, "Natürlich. Ich frage Maja nur nach Oskars Größe."),
        ("ursula", 8, "Sehr gut. Für Liv habe ich ein Buch gekauft, das war einfach."),
        (A, 9, "Klingt nach schönen Geschenken. Der grüne Pullover für Oskar wird sicher toll."),
        ("ursula", 10, "Hoffentlich passt er! Danke und bis bald."),
        (A, 10, "Bis bald, Frau Brandt!"),
    ],
    "S27": [
        (
            "maja",
            0,
            "Info: matleveransen byter dag från december. Den kommer på torsdagar mellan 18 och 19 istället för fredagar.",
        ),
        ("jonas", 1, "Varför då?"),
        ("maja", 2, "De har ändrat rutterna i vårt område. Första torsdagen blir 3 december."),
        ("liv", 3, "torsdag = fiol, jag är inte hemma förrän 17.30 iaf"),
        ("maja", 4, "Det löser sig, någon är alltid hemma på torsdagskvällar."),
        (
            A,
            5,
            "Noterat: från december kommer matleveransen på torsdagar kl 18–19 i stället för fredagar, första gången den 3 december.",
        ),
        ("jonas", 6, "Bra. Då kan vi ha fredagsmys utan att vänta på budet 😄"),
        ("oskar", 7, "TACOS"),
        ("liv", 8, "vegetariska tacos for me pls"),
        ("maja", 9, "Med fisk kanske? 😉"),
        ("liv", 10, "lol ja fisktacos funkar"),
    ],
    "S28": [
        ("maja", 0, "Hej! Hemma från Köpenhamn. Jonas blev SÅ överraskad 😍"),
        (A, 1, "Hej Maja! Vad roligt, då lyckades överraskningen. Hur var det?"),
        ("maja", 2, "Underbart. Tivoli i julskrud, rekommenderas."),
        (A, 3, "Låter magiskt!"),
        (
            "maja",
            5,
            "En ändring: bokcirkeln flyttar från december. Nu blir det andra torsdagen i månaden istället för första.",
        ),
        (
            A,
            6,
            "Okej, från december träffas bokcirkeln andra torsdagen i månaden. Fortfarande hos Karin?",
        ),
        ("maja", 7, "Ja, fortfarande hos Karin."),
        (A, 8, "Noterat. Då blir nästa gång den 10 december."),
        ("maja", 9, "Precis! Då hinner jag läsa klart boken också 😄"),
        (A, 10, "Smart. Jag flyttar påminnelsen till den 10 december."),
        ("maja", 11, "Tack, du är bäst."),
    ],
}

# question id -> (sv, de); English comes from world.json
QTEXT = {
    "Q01": ("När har jag fotbollsträning nu?", "Wann habe ich jetzt Fußballtraining?"),
    "Q02": (
        "När har Oskar fotbollsträning nuförtiden?",
        "Wann hat Oskar heutzutage Fußballtraining?",
    ),
    "Q03": ("Var tränar Oskar fotboll?", "Wo trainiert Oskar Fußball?"),
    "Q04": ("När har jag fiollektion?", "Wann habe ich Geigenunterricht?"),
    "Q05": ("Vad heter Livs fiollärare?", "Wie heißt Livs Geigenlehrerin?"),
    "Q06": ("Vad är jag allergisk mot?", "Wogegen bin ich allergisch?"),
    "Q07": ("Är Oskar allergisk mot något?", "Ist Oskar gegen etwas allergisch?"),
    "Q08": ("Var har Oskar sin EpiPen?", "Wo bewahrt Oskar seinen EpiPen auf?"),
    "Q09": ("Vilken matintolerans har jag?", "Welche Nahrungsmittelunverträglichkeit habe ich?"),
    "Q10": ("Kan Jonas dricka vanlig mjölk?", "Kann Jonas normale Milch trinken?"),
    "Q11": (
        "När fyller jag år och hur gammal blir jag i år?",
        "Wann habe ich Geburtstag und wie alt werde ich dieses Jahr?",
    ),
    "Q12": ("Hur gammal fyller mormor Ursula i år?", "Wie alt wird Oma Ursula dieses Jahr?"),
    "Q13": ("Vilka helger jobbar jag och var?", "An welchen Wochenenden arbeite ich und wo?"),
    "Q14": ("När är Volvons service?", "Wann ist der Service für den Volvo?"),
    "Q15": (
        "Vilken färg och modell har vår bil?",
        "Welche Farbe und welches Modell hat unser Auto?",
    ),
    "Q16": (
        "Vem är min bästa vän och vad heter hennes mamma?",
        "Wer ist meine beste Freundin und wie heißt ihre Mutter?",
    ),
    "Q17": ("Vem är Oskars klasslärare?", "Wer ist Oskars Klassenlehrer?"),
    "Q18": ("När landar Ursulas flyg till jul?", "Wann landet Ursulas Flug an Weihnachten?"),
    "Q19": (
        "Från när till när besöker jag familjen?",
        "Von wann bis wann besuche ich die Familie?",
    ),
    "Q20": ("Vad dricker min mamma på kvällen?", "Was trinkt meine Mutter am Abend?"),
    "Q21": ("När är min resa till München?", "Wann ist meine Reise nach München?"),
    "Q22": ("Äter Liv fisk?", "Isst Liv Fisch?"),
    "Q23": ("Sedan när har jag slutat äta kött?", "Seit wann esse ich kein Fleisch mehr?"),
    "Q24": ("Vilken dag hämtas soporna?", "An welchem Tag wird der Müll abgeholt?"),
    "Q25": ("Var var Oskars födelsedagskalas?", "Wo war Oskars Geburtstagsfeier?"),
    "Q26": (
        "Hur många kompisar bjöd jag in till mitt kalas?",
        "Wie viele Freunde habe ich zu meiner Feier eingeladen?",
    ),
    "Q27": ("När har jag tandläkartid?", "Wann habe ich meinen Zahnarzttermin?"),
    "Q28": ("När har Liv tandläkartid?", "Wann hat Liv ihren Zahnarzttermin?"),
    "Q29": (
        "Vilken ras är Kasper och hur gammal är han?",
        "Welche Rasse ist Kasper und wie alt ist er?",
    ),
    "Q30": ("Vad får Kasper varje morgon?", "Was bekommt Kasper jeden Morgen?"),
    "Q31": ("Vilken veterinär går Kasper till?", "Zu welchem Tierarzt geht Kasper?"),
    "Q32": (
        "Hur vill Maja helst bli kontaktad?",
        "Wie möchte Maja am liebsten kontaktiert werden?",
    ),
    "Q33": (
        "Vilket lopp sprang jag i september och hur långt var det?",
        "Welchen Lauf bin ich im September gelaufen und wie lang war er?",
    ),
    "Q34": (
        "Vilken tid fick Jonas på Lidingöloppet?",
        "Welche Zeit ist Jonas beim Lidingöloppet gelaufen?",
    ),
    "Q35": ("Vilken skola går Liv på?", "Auf welche Schule geht Liv?"),
    "Q36": ("När är vår skidresa?", "Wann ist unsere Skireise?"),
    "Q37": (
        "Varför ska min mammas födelsedagstårta inte vara söt?",
        "Warum soll der Geburtstagskuchen meiner Mutter nicht süß sein?",
    ),
    "Q38": ("Vem hämtar Oskar på tisdagar?", "Wer holt Oskar dienstags ab?"),
    "Q39": ("Vem hämtar Oskar på torsdagar?", "Wer holt Oskar donnerstags ab?"),
    "Q40": ("När kom min nya mobil?", "Wann kam mein neues Handy?"),
    "Q41": ("Har jag fortfarande simning på lördagar?", "Habe ich samstags noch Schwimmen?"),
    "Q42": ("När spelar Oskar innebandy?", "Wann spielt Oskar Unihockey?"),
    "Q43": ("Vilka är Ursulas favoritblommor?", "Was sind Ursulas Lieblingsblumen?"),
    "Q44": (
        "När träffas min bokcirkel från december?",
        "Wann trifft sich mein Buchclub ab Dezember?",
    ),
    "Q45": (
        "Vilken dag kommer matleveransen nu?",
        "An welchem Tag kommt die Lebensmittellieferung jetzt?",
    ),
    "Q46": ("När jobbar Liv på kaféet?", "Wann arbeitet Liv im Café?"),
    "Q47": ("Vad fick Oskar i födelsedagspresent?", "Was hat Oskar zum Geburtstag bekommen?"),
    "Q48": (
        "När fyller Oskar år och hur gammal blev han?",
        "Wann hat Oskar Geburtstag und wie alt ist er geworden?",
    ),
    "Q49": (
        "Vilka språk ska vi använda med Ursula?",
        "Welche Sprachen sollen wir mit Ursula sprechen?",
    ),
    "Q50": ("När ska Kasper vaccineras?", "Wann wird Kasper geimpft?"),
    "Q51": ("När fyller pappa år?", "Wann hat Papa Geburtstag?"),
    "Q52": (
        "Vad gör min mamma till Oskar i julklapp?",
        "Was macht meine Mutter für Oskar zu Weihnachten?",
    ),
    "H01": (
        "Vilka veckodagar har Oskar idrott nu, och vilka tider?",
        "An welchen Wochentagen hat Oskar jetzt Sport, und um welche Uhrzeit?",
    ),
    "H02": (
        "Vilka i familjen har matrestriktioner, och vilka är de?",
        "Wer in der Familie hat Einschränkungen beim Essen, und welche?",
    ),
    "H03": (
        "När hade jag fotbollsträning innan det ändrades i oktober?",
        "Wann hatte ich Fußballtraining, bevor es sich im Oktober geändert hat?",
    ),
    "H04": (
        "Vilket var det ursprungliga datumet för Volvons service innan den flyttades?",
        "Was war der ursprüngliche Termin für den Volvo-Service, bevor er verschoben wurde?",
    ),
    "H05": (
        "Hur gammal kommer Oskar att vara under vår skidresa i februari?",
        "Wie alt wird Oskar während unserer Skireise im Februar sein?",
    ),
    "H06": (
        "Krockar Livs tandläkartid med hennes fiollektion den dagen?",
        "Überschneidet sich Livs Zahnarzttermin mit ihrem Geigenunterricht an dem Tag?",
    ),
    "H07": (
        "Vad händer i familjen i december 2026?",
        "Was passiert in der Familie im Dezember 2026?",
    ),
    "H08": (
        "Vilka sporter håller Oskar på med nu, och vilka har han slutat med?",
        "Welche Sportarten macht Oskar jetzt, und womit hat er aufgehört?",
    ),
    "H09": (
        "Ska jag dricka kaffe på eftermiddagen när jag är på besök?",
        "Soll ich nachmittags Kaffee trinken, wenn ich zu Besuch bin?",
    ),
    "H10": (
        "Vad ska vi tänka på när det gäller mat och dryck för min mamma under hennes julbesök?",
        "Worauf sollen wir beim Essen und Trinken für meine Mutter während ihres Weihnachtsbesuchs achten?",
    ),
    "H11": (
        "Vem brukade hämta Oskar på onsdagar och fredagar, innan schemat ändrades?",
        "Wer hat Oskar früher mittwochs und freitags abgeholt, bevor sich der Plan geändert hat?",
    ),
    "H12": ("Vad gör Liv på torsdagar och lördagar?", "Was macht Liv donnerstags und samstags?"),
    "U01": ("Vilken är Kaspers favoritleksak?", "Was ist Kaspers Lieblingsspielzeug?"),
    "U02": ("Vilken skostorlek har Liv?", "Welche Schuhgröße hat Liv?"),
    "U03": ("Vad är Ursulas gatuadress i Hamburg?", "Wie lautet Ursulas Adresse in Hamburg?"),
    "U04": (
        "Vilken avdelning jobbar mamma på på sjukhuset?",
        "Auf welcher Station arbeitet Mama im Krankenhaus?",
    ),
    "U05": ("Vilket företag jobbar Jonas på?", "Für welche Firma arbeitet Jonas?"),
    "U06": ("Vad heter Oskars innebandytränare?", "Wie heißt Oskars Unihockey-Trainer?"),
    "L01": (
        "Planerar Liv att ge mig något i julklapp?",
        "Plant Liv, mir etwas zu Weihnachten zu schenken?",
    ),
    "L02": ("Funderar pappa på att byta jobb?", "Denkt Papa darüber nach, den Job zu wechseln?"),
    "L03": (
        "Har Oskar haft sönder något nyligen?",
        "Hat Oskar in letzter Zeit etwas kaputt gemacht?",
    ),
    "L04": ("Ska pappa flytta till Göteborg?", "Zieht Papa nach Göteborg?"),
}


def main():
    world = read_json(os.path.join(HERE, "world.json"))
    scenes = {s["id"]: s for s in world["scenes"]}
    assert set(SCENES) == set(scenes), "scene ids differ from world.json"
    assert set(QTEXT) == {q["id"] for q in world["questions"]}, (
        "question ids differ from world.json"
    )
    sessions = {}
    for sid, msgs in SCENES.items():
        sc = scenes[sid]
        allowed = {A, *sc["participants"]}
        assert all(m[0] in allowed for m in msgs), f"{sid}: speaker not in scene"
        assert [m[1] for m in msgs] == sorted(m[1] for m in msgs), f"{sid}: minutes not ascending"
        hour = 9 if sc["channel"] == "email" else 18
        base = dt.datetime.fromisoformat(sc["date"]).replace(hour=hour, tzinfo=TZ)
        sessions[sid] = {
            "date": sc["date"],
            "channel": sc["channel"],
            "participants": sc["participants"],
            "facts": sc["facts"],
            "validated": None,
            "author": "claude",
            "messages": [
                {
                    "speaker": s,
                    "text": t,
                    "created_at": (base + dt.timedelta(minutes=m, seconds=i)).isoformat(),
                }
                for i, (s, m, t) in enumerate(msgs)
            ],
        }
    questions = {
        q["id"]: {
            **q,
            "text": {"en": q["question_en"], "sv": QTEXT[q["id"]][0], "de": QTEXT[q["id"]][1]},
        }
        for q in world["questions"]
    }
    ds = {
        "author": "claude",
        "world_now": world["now"],
        "sessions": sessions,
        "questions": questions,
    }
    out = os.path.join(HERE, "dataset_claude.json")
    write_json(out, ds, ensure_ascii=False, indent=1)
    blob = json.dumps(ds, ensure_ascii=False, sort_keys=True)
    print(
        f"sessions={len(sessions)} messages={sum(len(s['messages']) for s in sessions.values())} questions={len(questions)}"
    )
    print("sha256", hashlib.sha256(blob.encode()).hexdigest()[:16])


if __name__ == "__main__":
    main()
