# Approval Gate i observasjonsmodus

GitHub Actions venter på Copilot-review, løste tråder og grønn CI før Aivar vurderer PR-en. Boten oppdaterer én kommentar i PR-en og publiserer detaljene i **PR risk assessment**. Ingen PR godkjennes eller merges automatisk.

| Status | Hva skjer? |
|---|---|
| `WAITING` | Venter på en PR som er klar for review, fullført Copilot-review av siste commit, alle tråder løst, ingen aktive endringskrav og verifisert grønn CI. Ingen modellkall. En tidligere kommentar oppdateres, ellers er boten stille. Se Actions-loggen for årsaken. |
| `APPROVED` | Alle fem spørsmål fikk `PASS`. PR-en ville blitt godkjent automatisk. |
| `MANUAL_REVIEW` | Risiko, usikkerhet eller feil ved innhenting eller vurdering krever menneskelig gjennomgang. |

Alle reviewtråder teller, også eldre tråder og tråder fra mennesker. Copilot kan fullføre uten funn. Etter en ny commit må Copilot gjennomgå den nye versjonen. Når alle trådene er løst, går boten videre til å undersøke om funnet faktisk er håndtert.

## Kjør lokalt

```sh
npm ci --ignore-scripts
npm test
python3 -m unittest discover -s tests -v
npm start
```

Åpne <http://127.0.0.1:8000/frontend/>. TODO-listen støtter å legge til, fullføre/gjenåpne og slette oppgaver. Data finnes bare i nettleserminnet og forsvinner ved omlasting. Ingen backend eller database. Designsystemet CSS er låst til 1.24.1 og serveres fra installerte npm-pakker.

Testene bruker ikke Aivar og trenger ingen hemmeligheter.

## GitHub-oppsett

1. Legg disse filene inn på **default branch (`main`)** før du tester nye PR-er. Kontrollkode hentes alltid derfra; workflow-endringer i test-PR-en aktiverer ikke nytt kontrolloppsett.
2. Aktiver GitHub Actions og sørg for at repository-/organisasjonspolicy tillater workflowens begrensede rettigheter og de SHA-låste Actions-versjonene.
3. Under **Settings → Environments → AIVAR_BASE_URL → Environment secrets**, legg inn:

   | Type | Navn | Verdi |
   |---|---|---|
   | Secret | `AIVAR_API_KEY` | Nøkkelen din |
   | Secret | `AIVAR_BASE_URL` | HTTPS API-baseadresse, inkludert eventuell `/v1`, uten `/chat/completions` |
   | Secret | `AIVAR_MODEL` | Eksakt DeepSeek-modell-ID fra Aivar |

   Miljøet og variabelen for API-adressen har samme navn. Workflowen kontrollerer at alle tre verdiene er satt. Rapporter bruker en hash av adressen og modellnavnet.

4. Konfigurer Copilot Code Review i GitHub, eller be om review manuelt for hver ny HEAD. En ferdig review på en eldre commit er ikke tilstrekkelig.
5. Opprett en PR som bare endrer eksempelappen. La CI og Copilot fullføre; rett funn eller svar med teknisk begrunnelse. Kontroller kommentaren og **PR risk assessment** på siste commit. Gjenåpne en tråd og kjør workflowen manuelt for å bekrefte at kommentaren går tilbake til `WAITING`. Manuell kjøring hopper aldri over forutsetningene.

Aivar forutsettes å tilby OpenAI-kompatibel `POST /chat/completions` og Bearer-autentisering. Dette er ikke bekreftet mot tjenesten. Manglende secrets stopper jobben. Uventet API-format, tidsavbrudd og ugyldig JSON gir `UNKNOWN`. Privat kildekode, relevante kommentarer og CI-metadata sendes til det konfigurerte endepunktet når vurderingen kjører; velg bare et endepunkt som er godkjent for disse dataene.

## Hendelser og resultat

- Nye PR-er/commits, gjenåpning og endret PR-beskrivelse utløser vurdering fra betrodd default branch.
- Review- og review-kommentarhendelser starter en separat, hemmelighetsfri varslingsworkflow. Når den er ferdig, avstemmer den betrodde workflowen åpne PR-er. Ingen artefakter eller kode fra varslingsworkflowen brukes som beslutningsgrunnlag. GitHub kan kreve godkjenning når Copilot utløser workflowen (`action_required`). Da kan neste planlagte kjøring eller en manuell kjøring hente reviewet.
- Vanlige PR-kommentarer utløser oppdatering. Botkommentarer utløser ingen kjøring. Vår egen vurderingskommentar holdes utenfor modellgrunnlaget.
- Tråder som løses/gjenåpnes, og endringer i CI, oppdages også ved periodisk avstemming omtrent hvert tiende minutt. GitHub kan forsinke eller droppe tidsstyrte kjøringer; dette er ikke en umiddelbar webhook-tjeneste.
- Uendret vurderingsgrunnlag gjenbrukes. En ny SHA eller endrede reviews, kommentarer, tråder, CI eller modellkonfigurasjon krever ny vurdering. Feilresultater kan forsøkes på nytt.
- Bruk **Actions → PR risk assessment → Run workflow** med PR-nummer for et tvunget nytt forsøk. Tomt nummer avstemmer åpne PR-er. `/risk-review` er ikke en egen kommando; kommentarer inngår i den automatiske flyten.

Checken viser spørsmål, begrunnelser, kodehenvisninger og review-fokus. Resultater knyttes til full HEAD SHA, og grunnlaget kontrolleres på nytt før publisering. Et løst diskusjonstema eller et svar fra utvikleren er ikke alene bevis på at et funn er håndtert.

| Svar | Risiko |
|---|---|
| Minst én `FAIL` | `HIGH` |
| Ellers minst én `UNKNOWN` | `UNKNOWN` |
| Ellers minst én `CONCERN` | `MEDIUM` |
| Alle fem `PASS` | `LOW` |

Manglende aktuell Copilot-review, ufullstendig kontekst og manglende verifikasjon kan aldri bli `LOW`. Vurderingen krever en bestått `Tests`-jobb fra dette repositoryets `.github/workflows/ci.yml`, med verifisert GitHub Actions-opprinnelse på relevant commit. En annen grønn sjekk kan ikke erstatte testkjøringen. Endringer i kontrollmekanismen, inkludert rotens `package.json` og `package-lock.json` som styrer testkommandoen og avhengighetene, krever menneskelig review uansett modellens svar. Checken er rådgivende, ikke en godkjennende review eller et bevis på at merge-kravene er oppfylt.

Modellsvar må inneholde `commit_sha`, nøyaktig `questions.q1`–`q5` med `status`, `reason` og `references`, og en `finding_dispositions`-liste med ett svar per Copilot-funn. Hvert funn har `finding_id`, `disposition` (`fixed`, `technically_justified`, `unresolved` eller `unverifiable`), begrunnelse og henvisninger. Kodehenvisninger har `{path, line, commit_sha}`; andre grunnlagshenvisninger har `{kind, id}`. Henvisninger valideres mot innhentet grunnlag, ikke bare som JSON. `unresolved` og `unverifiable` kan aldri gi `LOW`.

Fase 1 er bevisst begrenset til små testrepoer: maksimalt 100 kildefiler per SHA, 1 MiB kontekst, fem sider à 100 elementer per API-forbindelse, 4 MiB per HTTP-svar og 1 200 API-kall per kjøring. Overskredet grense, avkortet diff, binær-/submodulkontekst eller manglende sider gir `UNKNOWN`, ikke en vurdering av et ufullstendig utvalg. Nettverkskall har 30 sekunders tidsavbrudd; modellsvar er begrenset til 64 KiB. HTTPS er påkrevd for Aivar, og autentiserte forespørsler følger ikke omdirigeringer.

## Sikkerhetsgrenser

- Vurderingsworkflowen sjekker aldri ut eller kjører PR-kode. Kode hentes som data via GitHub API på bestemte commits.
- PR-tekst, kildekode, Copilot-funn og diskusjoner behandles som ubetrodde data. Modellens svar må ha gyldig struktur og verifiserbare henvisninger; modellen kan ikke velge samlet risiko eller publisere godkjenninger.
- Kontrollkode og modellkonfigurasjon kommer fra default branch/GitHub-konfigurasjon, ikke fra PR-en. CI kjører PR-testene i en separat jobb uten Aivar-nøkkel eller skriverettigheter.
- Vurderingsjobben leser blant annet commit-statuser (`statuses: read`) og skriver Checks. En egen jobb uten Aivar-hemmeligheter publiserer PR-kommentarer med `pull-requests: write`. Den leser resultatene fra samme kjøring og kontrollerer commit, målgren, tråder og review på nytt før publisering. Behold «Allow GitHub Actions to create and approve pull requests» deaktivert. Workflowen har ingen godkjenningskomponent eller App-nøkkel.
- Vurderingsaudit lagres i private Actions-artefakter i 14 dager. Artefaktene kan inneholde kode/funn; repositorytilgang og lagringspolicy må passe dataklassifiseringen. Hemmeligheter skal ikke logges.
- Prompt-injeksjon kan ikke elimineres av instruksjoner og JSON-validering alene. Fase 2 må undersøke falske `LOW` før dette brukes til godkjenning.

## Fase 2 og 3: ikke aktivert

Syntetiske PR-er er en funksjonstest, ikke tilstrekkelig validering av risikoklassifisering. Fase 2 trenger representative PR-er med menneskelig fasit, inkludert urettede funn, svake begrunnelser, utilsiktede sideeffekter, kritiske endringer, manglende tester og prompt-injeksjon. Prioriter å oppdage falske `LOW`.

Ved inspeksjonen 12. desember 2026 var repoet privat, `main` ubeskyttet og branch protection/rulesets avvist med HTTP 403: GitHub krevde Pro eller offentlig repository. App-installasjon og Copilot-oppsett er ikke verifisert. Kontroller gjeldende forhold på nytt før fase 3.

Faktisk auto-approval krever separat GitHub App med minst mulige rettigheter, validert modell, fungerende beskyttelsesregler og end-to-end-test av at Appens review teller. Godkjenning skal bruke `APPROVE` med aktuell `commit_id`, aldri merge eller bypass. Krev avvisning av utdaterte godkjenninger, bestått påkrevd CI, ingen uavklarte funn, samme HEAD og ingen kontrollregelendringer. Konfigurasjonsendringer og endret vurderingsgrunnlag må ikke kunne omgå ny kontroll selv uten ny HEAD. En slik komponent finnes ikke i fase 1.

GitHub-referanser: [review-API](https://docs.github.com/en/rest/pulls/reviews), [Actions-hendelser](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows), [branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches).
