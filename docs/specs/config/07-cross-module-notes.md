# Config 모듈 세부 설계 - 타 모듈 설계 시 참고

> 인덱스: [README.md](README.md)

# 타 모듈 설계 시 참고

- **Path-like 설정**: DB·data·PID·IPC socket·logs·secrets 경로는 [03-design-decisions.md](03-design-decisions.md)의 Ante instance/path contract를 SSOT로 삼는다. 다른 모듈은 CWD 기준 경로 조합을 문서화하지 않는다.
