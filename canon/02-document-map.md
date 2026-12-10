# Канон на L-euro: карта на документите

- **Статус:** чернова, 10 декември 2026 г. Обновява се в PR, който добавя,
  преименува или сменя статуса на документ ([инструкции §4](01-instructions.md#4-ред-за-промени)).
- **Лиценз:** CC BY 4.0

Колона „Стъпва на“ показва от кой документ зависи текстът. Страниците в
claude.ai са с ограничен достъп; при разминаване важи хранилището.

## Ниво 1. Нормативно

| Документ | Къде | Статус | Стъпва на |
|---|---|---|---|
| Спецификация L-euro v0.1 | [`spec/l-euro-spec-v0.1.md`](../spec/l-euro-spec-v0.1.md) | 0.1.0-draft, за коментари | — |
| Схема на правото | [`schemas/entitlement.schema.json`](../schemas/entitlement.schema.json) | v0.1 | спец. §5 |
| Схема на събитието | [`schemas/event.schema.json`](../schemas/event.schema.json) | v0.1 | спец. §6.1 |
| Схема на заявката за осребряване | [`schemas/redemption-request.schema.json`](../schemas/redemption-request.schema.json) | v0.1 | спец. §7.3 |
| Примери | [`examples/`](../examples/) | v0.1 | схемите |
| Референтна реализация (не е норма) | [`reference/depositary/`](../reference/depositary/README.md) | прототип на тестов възел | спец. §5–7, чернова на интерфейса за доставчици v0.4 |

## Ниво 2. Позиционно

| Документ | Къде | Статус | Стъпва на |
|---|---|---|---|
| Позиция на ЦСДТ за L-euro | [`docs/position-paper.bg.md`](../docs/position-paper.bg.md) | v0.2; т. „Посока на развитие“ в PR #11 | спецификацията |
| Карта на стандартите и рамка за БИС | [claude.ai](https://claude.ai/artifact/LegV1JAB7bQLPpfMLuLPPn); съкратено в Приложение А на позицията | 27.11.2026 | спецификацията |
| Управление | [`GOVERNANCE.md`](../GOVERNANCE.md) | предложение | — |
| Как да участвате | [`CONTRIBUTING.md`](../CONTRIBUTING.md) | действащо | `GOVERNANCE.md` |
| Изследователска бележка: спешен достъп | [`docs/research-emergency-access.md`](../docs/research-emergency-access.md) | изследване, не е част от спецификацията | — |

## Ниво 3. Производно

| Документ | Къде | Статус | Стъпва на |
|---|---|---|---|
| README (EN, BG) | [`README.md`](../README.md), [`README.bg.md`](../README.bg.md) | v0.1; „Direction“ в PR #11 | спецификация, позиция |
| Метаданни за цитиране | [`CITATION.cff`](../CITATION.cff), [`.zenodo.json`](../.zenodo.json), [`CHANGELOG.md`](../CHANGELOG.md) | v0.1.1-draft | хранилището |
| Zenodo | концепция [10.5281/zenodo.24580009](https://doi.org/10.5281/zenodo.24580009); v0.1.0-draft 24580010; v0.1.1-draft 24586408 | публикувано | съответния етикет |
| Питч за интегратора | [claude.ai](https://claude.ai/artifact/7ije4ox5rV6Xa51dCg2ErR) | 26.11.2026, да се сверим със спец. v0.1 | спецификация, позиция |
| Представяне за InnovationAmp | [claude.ai](https://claude.ai/artifact/SR4Ndge2BnuFNpd6JpWpq6) | 26.11.2026, да се сверим | спецификация, позиция |
| Обща облачна инфраструктура на ЦСДТ | [claude.ai](https://claude.ai/artifact/MdTZje4yvnGfDJW88rmvoS) | общ за проектите, с дневник на промените | [SolidarityLab/infra](https://github.com/SolidarityLab/infra) |
| Начална страница „депозитар за дигитални ваучери“ | [claude.ai](https://claude.ai/artifact/FAKxfA4Ay1KWAUsML4cXyJ) | ранна, да се сверим | спецификация |
| Техническа спецификация (страница) | [claude.ai](https://claude.ai/artifact/Mw5LaiGda8rWWQ1nXwTj5d) | **остаряло копие**, заменено от `spec/` | — |
| Отговори към оператори и партньори | извън хранилището | всеки отговор цитира версия на канона | [интерфейси](04-agent-interfaces.md) |

## Ниво 4. Работно

Работните документи са в споделената папка на проекта и не са публични, освен
ако не е казано друго.

| Документ | Къде | Към кое ниво води |
|---|---|---|
| Интерфейс за доставчици, чернови v0.1–v0.4 | `leuro-publish/drafts/supplier-interface-draft-v0.*.md` | спец. §8, v0.2 |
| Предложения за позицията | `leuro-publish/drafts/position-paper-*.md` | позиция |
| Пакет за публикуване и Zenodo | `leuro-publish/00–04-*.md`, `leuro-publish/zenodo/` | ниво 3 |
| Марка: чернови на лого | `leuro-publish/brand/drafts/` | — |
| Независим преглед v0.1 и сверки | `leuro-review/` | спец., позиция |
| Път към БИС и Rolling Plan | `leuro-bis/` | позиция §4.10 |
| Кулинарен граф (DKEP, хранителен профил на Syndical) | [claude.ai](https://claude.ai/artifact/JHai4ANKRNG39RZvctyT8y) | Syndical, спец. §8 |
| Борса за капацитет: резюме | [claude.ai](https://claude.ai/artifact/HEN8Kh4h4GzgVkP1THpqaq) | Syndical |
| Позициониране като работеща услуга (предложение) | [claude.ai](https://claude.ai/artifact/KEWV3WAy2Z8xPygHvs8zwT) | README, позиция, питч |
| Облачни услуги в Европа: цени | [claude.ai](https://claude.ai/artifact/EXdXenyS19FxpobWBSajyg) | инфраструктура |
| Родителски модели DTEP-S, DTEP-F | [`parents/`](../parents/) | исторически, без сила |

## Свързани хранилища

| Хранилище | Роля |
|---|---|
| [SolidarityLab/L-euro](https://github.com/SolidarityLab/L-euro) | канонът, спецификацията и референтната реализация |
| [SolidarityLab/infra](https://github.com/SolidarityLab/infra) | GitOps на тестовия възел; без тайни |
| [SolidarityLab/Syndical](https://github.com/SolidarityLab/Syndical) | празно; протокол за капацитет, предстои |
