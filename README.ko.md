<!-- hass-standards:header:start -->
# BLE ESL for Home Assistant

Bluetooth 저전력 전자가격표시기(ESL)에 레이아웃을 전송하는 Home Assistant 커스텀 통합입니다.

[English](README.md) | **한국어**

<!-- hass-standards:badges:start -->
[![Release](https://img.shields.io/github/v/release/eigger/hass-ble-esl?style=flat)](https://github.com/eigger/hass-ble-esl/releases)
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5?style=flat)](#설치)
[![Home Assistant minimum](https://img.shields.io/badge/HA-%E2%89%A5%202026.8.0-41BDF5?style=flat)](hacs.json)
[![Tests](https://img.shields.io/github/actions/workflow/status/eigger/hass-ble-esl/tests.yml?branch=main&style=flat&label=Tests)](https://github.com/eigger/hass-ble-esl/actions/workflows/tests.yml)
[![Validate](https://img.shields.io/github/actions/workflow/status/eigger/hass-ble-esl/validate.yml?branch=main&style=flat&label=Validate)](https://github.com/eigger/hass-ble-esl/actions/workflows/validate.yml)
[![License](https://img.shields.io/github/license/eigger/hass-ble-esl?style=flat)](LICENSE)
[![Downloads](https://img.shields.io/github/downloads/eigger/hass-ble-esl/latest/total?style=flat&color=41BDF5&label=Downloads)](https://github.com/eigger/hass-ble-esl/releases)
<!-- hass-standards:badges:end -->
<!-- hass-standards:header:end -->

![BLE ESL](custom_components/ble_esl/brand/logo.png)

Home Assistant 액션 한 번으로 전자종이 태그에 일정, 날씨, 센서 값, 사진을 표시할 수 있습니다. 전용 ESL 게이트웨이나 클라우드 서비스 없이 Bluetooth로 화면을 갱신하며, 태그는 배터리로 수개월에서 수년까지 동작할 수 있습니다.

| 2.1" (250×128) | 2.9" (296×128) | 4.2" (400×300) | 10.2" (960×640) |
| --- | --- | --- | --- |
| <img src="https://raw.githubusercontent.com/eigger/hass-ble-esl/main/docs/images/gicisky/21_1.png" alt="2.1 inch Gicisky" width="200" /> | <img src="https://raw.githubusercontent.com/eigger/hass-ble-esl/main/docs/images/gicisky/29_1.png" alt="2.9 inch Gicisky" width="200" /> | <img src="https://raw.githubusercontent.com/eigger/hass-ble-esl/main/docs/images/poshiji/poshiji_psj420_4color.png" alt="4.2 inch Poshiji PSJ-420" width="200" /> | <img src="https://raw.githubusercontent.com/eigger/hass-ble-esl/main/docs/images/gicisky/102_1.jpg" alt="10.2 inch Gicisky" width="200" /> |
| Gicisky | Gicisky | Poshiji PSJ-420 | Gicisky |

[YAML 예제 더 보기 (영어)](examples/README.md)

## 지원 태그

| 브랜드 | 프로토콜 | 크기 | 색상 | 실기기 검증 |
| --- | --- | --- | --- | --- |
| Hipoink | ETAG | 2.13" | BWR | 2.13" |
| Gicisky | PickSmart | 2.1"–10.2" | BW / BWR / BWRY | 목록의 모든 모델 |
| Poshiji | XTE | 1.54"–7.5" | BWRY | 2.13", 2.66", 2.9", 4.2", 7.5" |
| Zhsunyco | WOLINK | 1.54"–13.3" | BWR / BWRY | 1.54", 2.66", 2.9", 3.5", 3.7", 4.2" (BWRY) 및 2.9" (BWR) |
| Zhsunyco | easyTag | 1.54"–10.2" | BW / BWR | 미검증 |

[모델 코드, 해상도, 구매처 (영어)](docs/models.md)

## 주요 기능

- 사이드바의 **ESL Manager**에서 태그와 전송 상태를 확인합니다. 편집기에서 레이아웃을 디자인하고 미리 본 뒤 자동화용 YAML로 내보낼 수 있습니다.
- **쓰기 액션**은 [imagespec](https://github.com/eigger/imagespec) 요소와 Jinja 템플릿을 렌더링합니다. `ble_esl.write_guarded`는 쓰기 잠금(Write Lock)을 적용하고, 동일한 이미지를 건너뛰며, 연속 호출을 디바운스합니다.
- **태그 찾기**: `ble_esl.flash_led`가 PickSmart(Gicisky) BWRY 태그의 LED를 깜박입니다. 관리자 전용이 아닙니다.
- **진단 정보**에서 쓰기가 실패한 단계와 사용한 Bluetooth 어댑터 또는 프록시를 확인합니다.

## 요구사항

- **Home Assistant:** 2026.8.0 이상.
- **Bluetooth:** 활성 연결을 지원하는 Bluetooth 어댑터 또는 ESPHome Bluetooth 프록시. [Bluetooth](#bluetooth)를 참고하세요.
- **기기:** [지원 태그](#지원-태그)에 나열된 태그.

## 설치

<!-- hass-standards:installation:start -->
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eigger&repository=hass-ble-esl)
<!-- hass-standards:installation:end -->

1. 위 배지를 클릭해 마켓플레이스에서 저장소를 엽니다.
2. 저장소를 직접 추가하려면 **설정 → 마켓플레이스 → 링크에서 추가**에서 <https://github.com/eigger/hass-ble-esl>을 입력합니다. 안내가 표시되면 GitHub 계정을 연결합니다.
3. **설치**를 선택합니다. 재시작 안내가 표시되면 Home Assistant를 재시작합니다. 설치가 끝나면 [설정](#설정)으로 이동합니다.

Home Assistant 2026.11 이전 버전에서는 같은 배지가 HACS를 엽니다. [HACS 설정 (영어)](https://www.hacs.xyz/docs/use/)

## 설정

자동으로 발견된 태그는 **설정 → 기기 및 서비스**에서 확인합니다. 수동으로 등록하려면 **통합구성요소 추가 → BLE ESL**을 선택하세요.

**구성**에서 재시도 횟수, 중복 전송 방지, 디바운스 지연을 설정할 수 있습니다 (중복 전송 방지와 디바운스는 `ble_esl.write_guarded`에만 적용됩니다). WOLINK 또는 easyTag는 기기에 맞는 **모델**을 선택하세요. [통합 옵션](docs/ko/usage.md#옵션)

`hass-gicisky`나 `hass-zhsunyco`에서 옮겨오는 경우 BLE ESL에 태그를 다시 추가하고 `gicisky.write`를 `ble_esl.write`로 바꾸세요. 기존 페이로드를 재사용할 수 있습니다. [마이그레이션 가이드](docs/ko/migration.md)

### Bluetooth

ESPHome 프록시를 사용한다면 `bluetooth_proxy.active: true`를 켜세요. [스캔 옵션과 ESPHome 설정 예제](docs/ko/bluetooth.md)

BLE ESL은 첫 쓰기 때 페어링 없이 연결합니다. ETAG 제조사 앱을 닫고 여러 통합에서 같은 태그에 쓰지 않도록 하세요. [Bluetooth 프록시 가이드](https://github.com/eigger/blesession/blob/main/docs/bluetooth.ko.md)

## 빠른 시작

**개발자 도구 → 액션**에서 `ble_esl.write`를 선택하고 태그를 대상으로 지정하세요.

```yaml
action: ble_esl.write
target:
  device_id: <your device>
data:
  payload:
    - type: text
      value: Hello World!
      x: 10
      "y": 10
      size: 40
```

몇 초 뒤 태그가 갱신됩니다. 전송 전에 미리 보려면 `data` 아래에 `dry_run: true`를 추가하고 **Preview Content** 이미지 엔티티를 확인하세요. [페이로드 안내와 액션 예제](docs/payload.ko.md)

## AI 에이전트 (MCP)

이 통합은 **BLE ESL** LLM API를 등록합니다. [Model Context Protocol](https://www.home-assistant.io/integrations/mcp_server/) 통합(2026.10까지는 **Model Context Protocol Server**)을 추가한 뒤 다음 엔드포인트 중 하나로 연결하세요.

**전용 엔드포인트 `/api/mcp/ble_esl` (권장).** 지원 최소 버전인 Home Assistant 2026.8.0부터 사용할 수 있습니다. 별도의 MCP 서버로 등록하며, 도구 이름에 접두어가 붙지 않고 관리자만 사용할 수 있습니다.

**공용 엔드포인트 `/api/mcp`.** Home Assistant 버전에 따라 동작이 다릅니다.

- **2026.8–2026.9:** 통합을 추가할 때 BLE ESL을 선택합니다. 선택을 바꾸려면 항목을 삭제한 뒤 다시 추가하세요.
- **2026.10부터:** 통합 옵션에서 노출할 API와 관리자 요구 여부를 바꿀 수 있습니다. 새 항목은 기본적으로 모든 API를 노출하고 관리자만 허용합니다. 기존 항목은 API 선택을 유지합니다.
- **2026.11 이전:** 여러 API를 노출할 때 접두어가 붙습니다(예: `ble-esl__write_tag`).
- **2026.11부터:** 도구 이름이 충돌할 때만 네임스페이스가 붙으며 공용 엔드포인트에 읽기 전용 설정도 사용할 수 있습니다.

설정에 따라 관리자 접근이 필요하거나 쓰기 도구가 제외될 수 있습니다. BLE ESL 도구 자체도 관리자를 요구합니다.

두 방법 모두 Home Assistant의 전체 URL(예: `https://ha.example.com/api/mcp/ble_esl`)을 쓰고 **관리자**로 로그인해야 합니다. MCP 인증 규격을 지원하는 클라이언트는 Home Assistant 로그인 페이지를 열고(Home Assistant가 `/.well-known/oauth-authorization-server`와 `/.well-known/oauth-protected-resource`를 제공합니다), 그렇지 않으면 장기 액세스 토큰을 `Authorization: Bearer <토큰>`으로 보냅니다. 클라우드에서 동작하는 클라이언트는 Home Assistant에 인터넷으로 접속할 수 있어야 합니다.

| 도구 | 용도 |
| --- | --- |
| `list_tags` | 태그의 주소, 라벨 ID, 이름, 영역, 라벨, 캔버스 `width` x `height`, `colors`(BW, BWR, BWRY)와 팔레트, 배터리, Write Lock, 마지막 쓰기. `query`로 거를 수 있습니다. `rotate`가 90 또는 270이면 그리는 캔버스의 가로와 세로가 바뀝니다. |
| `get_payload_guide` | 설치된 imagespec에서 만든 규칙과 주요 [payload](docs/payload.ko.md) 요소. `element`를 주면 해당 요소의 모든 옵션을 보여 줍니다. |
| `write_tag` | 태그에 그립니다. `tag`는 주소, 라벨 ID, 기기 이름, 기기 ID 중 하나입니다. `payload`(imagespec 요소 목록, 권장: 태그 팔레트에 맞는 선명한 글자와 도형)와 `image`(https URL 또는 `data:image/...;base64` URL, 캔버스에 맞춰 넣음) 중 정확히 하나를 줍니다. `rotate`, `background`, `dry_run`, `wait`(기본 true: 최대 45초 기다린 뒤 쓰기가 계속되는 동안 `in_progress`로 응답)도 있습니다. |
| `draft_automation` | 태그에 그리는 Home Assistant 자동화 초안을 만들고, 실제 Home Assistant로 검증합니다. `payload`에는 Jinja 템플릿(예: `{{ states('sensor.temp') }}`)을 쓸 수 있으며, 현재 상태로 렌더링해 `write_tag`와 같은 기준으로 검사합니다. YAML에는 템플릿이 그대로 남아 태그가 항상 최신 값을 보여줍니다. `triggers`, `conditions`, `alias`, `description`, `mode`(`write` 또는 `guarded`), `rotate`, `background`, `preview`(렌더링한 payload를 태그로 보내지 않고 드라이런해 태그의 **Preview Content** 이미지에 반영)도 받습니다. 응답은 `ok` 또는 `invalid`이며 `automation_yaml`, `errors`, `warnings`를 담습니다. |

관리자에게는 `write_tag` 설명에 태그별 크기와 팔레트(최대 20개)가 함께 나열되어, 에이전트가 그리기 전에 캔버스를 알 수 있습니다. 통합은 맞지 않는 이미지를 레터박스로 맞추고 다른 색은 가장 가까운 팔레트 색으로 바꾸므로, `write_tag`는 인라인 `data:` 이미지(`image` 또는 `payload`의 `dlimg`)의 크기가 캔버스와 다르거나 픽셀의 일부 이상이 팔레트 색이 아니면 `warnings`로 알리고 다시 그리는 방법을 덧붙입니다. 글자와 도형은 `payload`를 권장합니다.

`write_tag`에는 두 가지 `mode`가 있습니다. `write`(기본)는 `ble_esl.write`처럼 항상 보냅니다. `guarded`는 `ble_esl.write_guarded`처럼 동작해 태그의 **Write Lock**이 켜져 있거나, **Prevent Duplicate Send** 옵션이 켜져 있는데 이미지가 그대로면 보내지 않지만(`locked`, `duplicate`), 디바운스는 하지 않으므로 응답이 실제 결과입니다. `dry_run`은 렌더링만 하며 태그의 **Preview Content** 이미지로 확인할 수 있습니다.

`draft_automation`은 아무것도 저장하지 않습니다. 관리자가 YAML을 새 자동화에 붙여넣고(**설정 → 자동화 및 장면 → 자동화 만들기 → YAML로 편집**) **작업 실행**으로 시험하면 됩니다. 에이전트는 템플릿, 트리거, 액션에 대한 Home Assistant의 검증 오류를 그대로 받아 스스로 고칠 수 있습니다. 템플릿은 일반 값(글자, 숫자, 색)에만 쓸 수 있고, `type`, `elements`, `url`, `dlimg`의 모든 값, 키에는 쓸 수 없으며, 템플릿 결과가 목록이나 객체가 되는 것은 데이터 필드에서만 허용됩니다. 렌더링된 payload에는 `write_tag`와 같은 제한이 적용되지만, 저장된 자동화는 직접 작성한 자동화처럼 신뢰 모드로 실행되므로(로컬 이미지 허용) 저장하기 전에 YAML을 꼭 읽어 보세요. `draft_automation`은 단순한 템플릿(상태와 속성, 기본 필터와 테스트, 비교, `if`)만 미리보기합니다. 그 밖의 템플릿(정규식 필터, `*`, `**`, `%`, `format`, `replace`, `{% set %}`, `{% for %}`, `range`, 인자를 더 받는 `map`, 긴 구분자나 계산된 구분자를 쓴 `join`, 1000자를 넘는 템플릿 등)은 YAML에 작성한 그대로 남지만 평가하거나 검사하지 않고 경고만 하며, 폭주하는 정규식이나 거대한 문자열이 Home Assistant를 멈출 수 있기 때문입니다. 그 부분은 YAML을 직접 읽어 확인하세요. 존재하지 않는 이름(예: 철자가 틀린 함수)은 오류로 처리합니다. 자동화가 실행될 때만 존재하는 값(`trigger`, `this`, `variables`, 예보 같은 액션 응답)은 미리보기에 반영되지 않고 경고로 알려 줍니다. 트리거와 조건에 없는 엔터티가 있어도 경고합니다. `triggers`가 없으면 직접 추가해야 한다는 경고가 함께 옵니다. `preview`는 드라이런이므로 5초에 한 번 제한에 포함되며, 너무 일찍 요청하면 미리보기 없이 초안만 돌려줍니다.

보안: 내용은 읽은 글에 속았을 수도 있는 언어 모델이 만들므로, 직접 작성한 payload보다 엄격하게, 메모리(약 1 GiB)와 시간이 제한된 별도 프로세스에서 렌더링합니다(한 번에 하나씩, 20초가 지나면 종료. macOS처럼 메모리를 제한할 수 없는 플랫폼에서는 시간과 CPU 제한만 적용). 로컬 이미지 파일과 `http://`는 거부하고, `dlimg`는 `data:`와 `https://` URL만 받으며, 사설·루프백·링크 로컬 등 공인이 아닌 주소로 해석되는 호스트는 차단합니다(리디렉션마다 검사). 이미지는 5 MB와 12메가픽셀, 검토된 요소 유형만 허용하고, 크기와 좌표는 태그 캔버스를 기준으로 제한하며, 텍스트는 값당 2000자, payload는 200개 요소, `plot`은 엔티티 4개와 24시간 기록으로 제한되고, 도구는 관리자만 쓸 수 있습니다. 태그마다 LLM 쓰기는 30초에 한 번, `dry_run`은 5초에 한 번만 받습니다. 에이전트가 그린 내용은 모든 사용자가 태그의 이미지 엔티티에서 볼 수 있습니다.

<a name="제한사항과-주의"></a>

## 중요 제한사항

> [!WARNING]
> 표의 실기기 검증 목록에 없는 WOLINK 프리셋과 모든 easyTag 프리셋은 기술 사양을 바탕으로 만들었습니다. 사용해 보셨다면 [Discussions](https://github.com/eigger/hass-ble-esl/discussions)에 모델과 결과를 공유해 주세요.

- 그 외 XTE 크기는 화면 크기만 반영한 프리셋을 직접 선택합니다. 기기와 맞지 않는 프리셋을 선택하면 전송에 성공해도 화면이 깨질 수 있습니다.
- 센서 값이 바뀔 때 태그를 갱신하려면 Home Assistant 자동화를 사용하세요. 배터리를 오래 쓰려면 갱신 간격을 충분히 두세요.

## 문서

| 주제 | 한국어 | English |
| --- | --- | --- |
| 사용법과 옵션 | [한국어](docs/ko/usage.md) | [English](docs/usage.md) |
| ESL Manager와 디자이너 | [한국어](docs/ko/designer.md) | [English](docs/designer.md) |
| 디자인 템플릿 | [한국어](docs/ko/design-templates.md) | [English](docs/design-templates.md) |
| 페이로드 안내 | [한국어](docs/payload.ko.md) | [English](docs/payload.md) |
| 액션, 엔티티, 글꼴 | — | [English](docs/actions.md) |
| Bluetooth 설정 | [한국어](docs/ko/bluetooth.md) | [English](docs/bluetooth.md) |
| 문제 해결 | [한국어](docs/troubleshooting.ko.md) | [English](docs/troubleshooting.md) |
| 마이그레이션 | [한국어](docs/ko/migration.md) | [English](docs/migration.md) |
| 프로토콜 노트 | — | [ETAG](docs/etag.md), [XTE](docs/xte.md) |
| 개발 | — | [테스트와 개발](docs/development.md), [프로토콜 추가](custom_components/ble_esl/esl_ble/README.md) |

## 문제 해결과 진단

- 쓰기 실패를 제보할 때는 **기기 페이지 → ⋮ → 진단 다운로드**에서 태그의 진단 파일을 첨부해 주세요. [공유 전 가려야 할 정보](docs/troubleshooting.ko.md#올리기-전에-민감-정보-제거)
- Poshiji 프리셋을 직접 선택했다면 패널 크기, 선택한 프리셋, 전송 결과를 함께 알려 주세요.

<!-- hass-standards:support:start -->
## 지원

- [Issues](https://github.com/eigger/hass-ble-esl/issues): 버그를 신고하거나 기능을 요청하세요.
- [Discussions](https://github.com/eigger/hass-ble-esl/discussions): 질문하고 사용 경험을 공유하세요.
<!-- hass-standards:support:end -->

<!-- hass-standards:related-projects:start -->
## 관련 프로젝트

- [imagespec](https://github.com/eigger/imagespec): `payload:` 뒤의 렌더러입니다.
- [Stash](https://github.com/eigger/stash): ESL 태그에 라벨을 출력하는 가정 재고 관리자입니다.
- [hass-gicisky](https://github.com/eigger/hass-gicisky): 보관 처리된 BLE ESL의 전신입니다.
<!-- hass-standards:related-projects:end -->

<!-- hass-standards:license:start -->
## 라이선스

[MIT License](LICENSE) 라이선스로 배포됩니다.
<!-- hass-standards:license:end -->
