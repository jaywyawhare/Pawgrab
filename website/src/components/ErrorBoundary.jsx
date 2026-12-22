import { Component } from 'react'
import CenteredPage from './CenteredPage'

export default class ErrorBoundary extends Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false }
  }

  static getDerivedStateFromError() {
    return { hasError: true }
  }

  render() {
    if (this.state.hasError) {
      return (
        <CenteredPage>
          <h1 style={{
            fontFamily: 'var(--font-display)',
            fontSize: '1.5rem',
            fontWeight: 700,
            marginBottom: '0.75rem',
          }}>
            Something went wrong
          </h1>
          <p style={{
            fontSize: '1rem',
            color: 'var(--text-2)',
            marginBottom: '2rem',
          }}>
            An unexpected error occurred.
          </p>
          <button
            onClick={() => {
              this.setState({ hasError: false })
              window.location.reload()
            }}
            style={{
              padding: '0.7rem 1.5rem',
              borderRadius: 'var(--radius)',
              fontSize: '0.925rem',
              fontWeight: 600,
              background: 'var(--accent)',
              color: 'var(--bg)',
              border: 'none',
              cursor: 'pointer',
            }}
          >
            Reload Page
          </button>
        </CenteredPage>
      )
    }

    return this.props.children
  }
}
