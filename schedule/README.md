# Region → IP 스케줄 측정 대시보드

매시간 EventBridge가 Lambda를 호출하고, Lambda가 Chicago Local Zone / Virginia Region EC2에 SSM probe를 보낸 뒤 결과를 DynamoDB와 S3 `data/history.json`에 저장합니다. CloudFront가 이 정적 사이트를 제공합니다.

## 아키텍처

```text
EventBridge (rate 1 hour)
  → Lambda (SSM SendCommand × Chicago + Virginia, 병렬)
      → DynamoDB (전체 런 기록)
      → S3 data/history.json + data/runs/<id>.json
CloudFront → S3 (index.html / Chart.js 대시보드)
```

## 파일

| 파일 | 역할 |
|---|---|
| `lambda_function.py` | 스케줄 프로브 핸들러 |
| `index.html` / `styles.css` / `app.js` | 대시보드 UI + 지연 추이 그래프 |
| `data/history.json` | 로컬 시드(설치 시 원격에 없을 때만 업로드) |

## 사용

```bash
# 1) probe EC2 준비
python installer_region_to_ip.py --ip 50.149.100.145

# 2) 스케줄 스택 + 대시보드
python installer_region_to_ip_schedule.py

# 3) 즉시 1회 실행
python installer_region_to_ip_schedule.py --run-now

# HTML만 재배포
python installer_region_to_ip_schedule.py --deploy-site-only

# 스케줄 스택만 삭제 (EC2는 유지)
python installer_region_to_ip_schedule.py --destroy --yes
```

설치가 끝나면 `config_region_to_ip_schedule.json`의 `dashboard_url`로 결과를 확인합니다.
