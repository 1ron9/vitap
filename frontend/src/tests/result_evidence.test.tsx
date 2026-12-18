// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { AppProvider } from '@/app/state'
import { DataProvider } from '@/data/db'
import { Result } from '@/screens/scan/Result'

describe('Result API evidenceSources interaction', () => {
  it('opens Chi tiết chuyên môn and Xem trích dẫn for API evidenceSources', () => {
    render(
      <MemoryRouter initialEntries={['/?role=member']}>
        <AppProvider>
          <DataProvider overrideEmail="patient.ddi@vitap.vn">
            <Result
              drugs={[
                { name: 'Warfarin', strength: '5mg' },
                { name: 'Aspirin', strength: '81mg' },
              ]}
              realOcr
              realPairs={[
                {
                  a: 'Warfarin',
                  b: 'Aspirin',
                  status: 'INTERACTION_FOUND',
                  severity: 'major',
                  text: 'Tăng nguy cơ xuất huyết tiêu hóa.',
                  sources: [],
                  evidenceSources: [
                    {
                      source_name: 'DDInter 2.0',
                      version: '2.0',
                      excerpt: 'Major bleeding risk',
                    },
                    {
                      source_name: 'DrugBank',
                      version: '1.5',
                      excerpt: null,
                    },
                  ],
                },
              ]}
              onFix={() => {}}
              onRestart={() => {}}
              onBack={() => {}}
              backLabel="Quay lại"
            />
          </DataProvider>
        </AppProvider>
      </MemoryRouter>,
    )

    fireEvent.click(screen.getByRole('button', { name: /Chi tiết chuyên môn/i }))
    expect(screen.getByText(/v2\.0/i)).toBeTruthy()
    const citeBtn = screen.getByRole('button', { name: /Xem trích dẫn/i })
    fireEvent.click(citeBtn)
    expect(screen.getByText(/Major bleeding risk/i)).toBeTruthy()
    expect(screen.getByText(/Đã đối chiếu từ cơ sở dữ liệu tương tác thuốc\./i)).toBeTruthy()
  })
})
